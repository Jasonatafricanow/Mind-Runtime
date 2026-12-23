"""Behavioral & acceptance tests for Mind-Runtime Multi-Agent HTTP API."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mind_runtime.contracts import RuntimeState, Scope, ScopeDomain, SyncFields
from mind_runtime.expression.context import DecisionContextConfig
from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app
from mind_runtime.state.persistence import SqliteStateBackend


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


class _FakeMrMemServer:
    """Minimal MR-Mem /search server returning a fixed fact for delivery verification."""

    def __init__(self, fact: str, *, mem_id: str = "mem-1") -> None:
        self.fact = fact
        self.mem_id = mem_id
        self.searches: list[dict[str, Any]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/search":
                    parent.searches.append(body)
                    resp = {"data": [{"id": parent.mem_id, "content": parent.fact}]}
                    encoded = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.end_headers()
                    self.wfile.write(encoded)
                else:
                    self.send_response(404)
                    self.end_headers()

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_xiyue_and_kayla_isolated_distinct_personas_and_no_scalar_slow_score(
    tmp_path: Path,
) -> None:
    """Finding 1 acceptance (new DB + restart): fast affect persists, no scalar slow score."""
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="user")
    client = TestClient(create_app(pool))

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
    assert res1["durable_units"][0]["evidence_id"] == f"ev-{body1['interaction_id']}"

    assert not (tmp_path / "agents" / "kayla").exists()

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
    c2 = client.post(
        "/v1/turns/commit",
        json={
            "agent_id": "kayla",
            "interaction_id": b2.json()["interaction_id"],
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
    assert c2.json()["affect_deltas"]["agent.affect.excitement"] > 0

    xiyue_states = _latest_states(tmp_path / "agents" / "xiyue" / "cognition_state.sqlite")
    kayla_states = _latest_states(tmp_path / "agents" / "kayla" / "cognition_state.sqlite")

    assert xiyue_states["agent.affect.anxiety"][0] == 1
    assert float(xiyue_states["agent.affect.anxiety"][1]) > 0.25  # type: ignore[arg-type]
    assert "agent.longitudinal.relationship_security" not in xiyue_states

    assert kayla_states["agent.affect.excitement"][0] == 1
    assert float(kayla_states["agent.affect.excitement"][1]) > 0.45  # type: ignore[arg-type]
    assert "agent.longitudinal.relationship_security" not in kayla_states

    health = client.get("/health").json()
    assert health["agents"] == ["kayla", "xiyue"]
    assert health["agent_status"]["xiyue"]["persona_id"] == "xiyue_v0"
    assert health["agent_status"]["kayla"]["persona_id"] == "kayla_v0"
    pool.close()

    # Finding 1 legacy DB acceptance: even if an older DB already holds
    # `agent.longitudinal.relationship_security = 0.42`, restarting the pool
    # MUST NOT surface that superseded numeric score in Body prompt_block.
    state_db = tmp_path / "agents" / "xiyue" / "cognition_state.sqlite"
    legacy_db = SqliteStateBackend(state_db)
    try:
        now = datetime.now(UTC)
        scope = Scope(domain=ScopeDomain.AGENT, agent_id="xiyue_v0", persona_id="xiyue_v0")
        legacy_db.save_state(
            RuntimeState(
                state_id="legacy-slow-1",
                scope=scope,
                dimension="agent.longitudinal.relationship_security",
                value=0.42,
                status="active",
                valid_from=now,
                valid_until=None,
                relevant_until=None,
                last_observed_at=now,
                evidence_refs=("ev-legacy",),
                transition_refs=(),
                updated_at=now,
                origin_runtime_id="xiyue",
                version=1,
                sync=SyncFields(scope, "xiyue", "legacy-slow-1", 1, "idem-legacy-slow-1"),
            )
        )
    finally:
        legacy_db.close()

    restarted_pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="user")
    try:
        restarted_client = TestClient(create_app(restarted_pool))
        b_next = restarted_client.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "明天中午有空吗？", "session_id": "s-xiyue"},
        )
        assert b_next.status_code == 200
        prompt_block = b_next.json()["prompt_block"]
        assert "relationship_security" not in prompt_block
        assert "0.42" not in prompt_block
    finally:
        restarted_pool.close()


def test_admitted_mr_mem_history_reaches_body_prompt_block(tmp_path: Path) -> None:
    """Finding 2 acceptance: admitted MR-Mem fact appears verbatim in final prompt_block."""
    fact = "The archived instrument is a marimba."
    srv = _FakeMrMemServer(fact)
    pool_on = MultiAgentRuntimePool(
        storage_root=tmp_path / "with_mrmem",
        default_user_id="user",
        mr_mem_url=srv.url,
    )
    pool_off = MultiAgentRuntimePool(
        storage_root=tmp_path / "without_mrmem",
        default_user_id="user",
    )
    try:
        c_on = TestClient(create_app(pool_on))
        b_on = c_on.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "What is the archived instrument?"},
        )
        assert b_on.status_code == 200
        assert fact in b_on.json()["prompt_block"]

        c_off = TestClient(create_app(pool_off))
        b_off = c_off.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "What is the archived instrument?"},
        )
        assert b_off.status_code == 200
        assert fact not in b_off.json()["prompt_block"]
    finally:
        pool_on.close()
        pool_off.close()
        srv.close()


def test_real_mr_mem_semantic_hash_id_and_natural_language_content_returns_200(
    tmp_path: Path,
) -> None:
    """E2E HTTP regression: real MR-Mem semantic-<64hex> id + floats/words/timestamp returns 200."""
    hex64 = "a" * 64
    real_id = f"line:semantic-{hex64}"
    content = (
        "2026-12-08T09:30:00Z Total was 63.02 (fee 19.95) on Python 3.12; "
        "user mentioned curiosity, initiative, and anger during the discussion."
    )
    srv = _FakeMrMemServer(content, mem_id=real_id)
    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "mrmem_real_hash",
        default_user_id="user",
        mr_mem_url=srv.url,
    )
    try:
        client = TestClient(create_app(pool))
        resp = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "Remember the 63.02 order and Python 3.12 note?",
                "channel": "weixin",
                "session_id": "s-mrmem-real",
                "message_id": "m-real-1",
            },
        )
        assert resp.status_code == 200
        prompt_block = resp.json()["prompt_block"]
        assert content in prompt_block
        assert f"semantic-{hex64}" not in prompt_block
        assert "history_1" in prompt_block
    finally:
        pool.close()
        srv.close()


def test_fast_affect_crossing_bands_changes_qualitative_body_guidance_without_numbers(
    tmp_path: Path,
) -> None:
    """Finding 3 acceptance: distinct affect bands yield distinct qualitative Body prompts."""
    pool_warm = MultiAgentRuntimePool(storage_root=tmp_path / "warm", default_user_id="user")
    pool_fric = MultiAgentRuntimePool(storage_root=tmp_path / "fric", default_user_id="user")
    try:
        cw = TestClient(create_app(pool_warm))
        cf = TestClient(create_app(pool_fric))

        # Turn 1A: warm signal keeps anxiety in low band (calm_and_grounded)
        bw1 = cw.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "谢谢你一直这么耐心地听我说。"},
        ).json()
        cw.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": bw1["interaction_id"],
                "raw_body_response": _wrap(
                    "随时都在呀。",
                    [
                        {
                            "quote": "谢谢你一直这么耐心地听我说",
                            "kind": "interpersonal",
                            "status": "settled",
                            "durable": False,
                            "summary": "用户表达感谢",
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

        # Turn 1B: friction signal pushes anxiety above 0.28 into cautious_and_attentive
        bf1 = cf.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "不好意思，明天晚上的晚饭我临时加班去不了了。"},
        ).json()
        cf.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": bf1["interaction_id"],
                "raw_body_response": _wrap(
                    "没事，工作要紧。",
                    [
                        {
                            "quote": "明天晚上的晚饭我临时加班去不了了",
                            "kind": "commitment",
                            "status": "retracted",
                            "durable": True,
                            "summary": "用户取消晚饭",
                            "relational_signal": {
                                "polarity": "friction",
                                "intensity": "high",
                                "facet": "reliability",
                            },
                        }
                    ],
                ),
            },
        )

        # Turn 2: identical follow-up prompt yields DIFFERENT qualitative SURFACE_V1 guidance
        follow_up = {"agent_id": "xiyue", "message": "你现在在干嘛呀？"}
        pw2 = cw.post("/v1/turns/begin", json=follow_up).json()["prompt_block"]
        pf2 = cf.post("/v1/turns/begin", json=follow_up).json()["prompt_block"]

        guidance_w = pw2.split("<mr_ir>")[0]
        guidance_f = pf2.split("<mr_ir>")[0]
        assert guidance_w != guidance_f
        # No raw internal affect numbers or dimension names leak into Surface guidance
        assert "agent.affect." not in guidance_w
        assert "agent.affect." not in guidance_f
        assert "relationship_security" not in guidance_w
        assert "relationship_security" not in guidance_f
    finally:
        pool_warm.close()
        pool_fric.close()


def test_overlapping_begin_returns_409_and_late_commit_after_ttl_returns_turn_expired(
    tmp_path: Path,
) -> None:
    """B3 & TTL consistency: overlapping begin -> 409; late commit after TTL -> turn_expired."""
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", turn_ttl_s=0.10)
    client = TestClient(create_app(pool))

    b1 = client.post("/v1/turns/begin", json={"agent_id": "xiyue", "message": "turn A"})
    assert b1.status_code == 200

    # Overlapping begin on xiyue MUST immediately fail with 409, not block.
    b2 = client.post("/v1/turns/begin", json={"agent_id": "xiyue", "message": "turn B"})
    assert b2.status_code == 409

    # Kayla is completely unaffected while xiyue has an active turn.
    bk = client.post("/v1/turns/begin", json={"agent_id": "kayla", "message": "kayla turn"})
    assert bk.status_code == 200
    assert (
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "kayla", "interaction_id": bk.json()["interaction_id"]},
        ).json()["ok"]
        is True
    )

    # Wait past TTL, then attempt late commit -> MUST reject with turn_expired & keep DB clean.
    time.sleep(0.18)
    late = client.post(
        "/v1/turns/commit",
        json={
            "agent_id": "xiyue",
            "interaction_id": b1.json()["interaction_id"],
            "raw_body_response": _wrap(
                "迟到的回复。",
                [
                    {
                        "quote": "turn A",
                        "kind": "interpersonal",
                        "status": "settled",
                        "durable": False,
                        "summary": "迟到测试",
                        "relational_signal": {
                            "polarity": "friction",
                            "intensity": "high",
                            "facet": "trust",
                        },
                    }
                ],
            ),
        },
    ).json()
    assert late["ok"] is False
    assert late["reason"] == "turn_expired"
    assert late["applied"] is False
    assert late["prose"] == "迟到的回复。"
    # State DB was NOT mutated by the expired commit
    assert _latest_states(tmp_path / "agents" / "xiyue" / "cognition_state.sqlite") == {}

    # A new turn on xiyue immediately succeeds after expiry.
    b3 = client.post("/v1/turns/begin", json={"agent_id": "xiyue", "message": "turn C"})
    assert b3.status_code == 200
    assert b3.json()["interaction_id"] != b1.json()["interaction_id"]
    pool.close()


def test_empty_message_id_generates_unique_interaction_ids(tmp_path: Path) -> None:
    """B4 regression: consecutive turns with empty message_id must get unique interaction_ids."""
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents")
    client = TestClient(create_app(pool))

    ids: list[str] = []
    for idx in range(3):
        b = client.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": f"hello {idx}", "session_id": "same-sess"},
        )
        assert b.status_code == 200
        iid = b.json()["interaction_id"]
        ids.append(iid)
        c = client.post(
            "/v1/turns/commit",
            json={"agent_id": "xiyue", "interaction_id": iid, "raw_body_response": f"reply {idx}"},
        )
        assert c.status_code == 200 and c.json()["ok"] is True

    assert len(set(ids)) == 3
    pool.close()


def test_invalid_agent_id_auth_limits_and_fail_closed_dc(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="memory.mr_mem_projection"):
        MultiAgentRuntimePool(
            storage_root=tmp_path / "bad",
            mr_mem_url="http://127.0.0.1:8879",
            decision_context_config=DecisionContextConfig(
                allowed_situation_facts=(),
                affect_rules=(),
                persona_style_constraints=(),
                allowed_history_kinds=(),
                max_history_items=4,
                max_prior_expression_chars=32,
                max_item_chars=160,
                max_items=16,
                max_render_chars=2048,
            ),
        )

    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "agents",
        max_agents=1,
        allowed_agents=frozenset({"xiyue", "kayla"}),
    )
    client = TestClient(create_app(pool, bearer_token="secret-token"))
    hdr = {"Authorization": "Bearer secret-token"}

    assert (
        client.post("/v1/turns/begin", json={"agent_id": "xiyue", "message": "hi"}).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/turns/begin", headers=hdr, json={"agent_id": "../escape", "message": "hi"}
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/v1/turns/begin", headers=hdr, json={"agent_id": "other", "message": "hi"}
        ).status_code
        == 403
    )

    b = client.post("/v1/turns/begin", headers=hdr, json={"agent_id": "xiyue", "message": "hi"})
    assert b.status_code == 200
    assert (
        client.post(
            "/v1/turns/begin", headers=hdr, json={"agent_id": "kayla", "message": "hi"}
        ).status_code
        == 429
    )
    pool.close()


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
    pool.close()


def test_situation_closure_quantification_and_ow_live_isolation(tmp_path: Path) -> None:
    """Situation facts + occurred_at + read-only quantification + isolated live OW panel."""
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="user")
    try:
        client = TestClient(create_app(pool))

        # Naive occurred_at must be rejected with 400 (no timezone).
        bad = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "早上好呀",
                "occurred_at": "2026-12-08T08:30:00.123456",
            },
        )
        assert bad.status_code == 400

        # Aware occurred_at with microseconds returns 200 (no 503 float isolation false positive)
        # and injects the 4 qualitative situation facts into prompt_block.
        now_with_us = (datetime.now(UTC) - timedelta(seconds=1)).replace(
            microsecond=654321
        ).isoformat()
        b1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "今天开会好累，晚点我们一起吃饭吧。",
                "channel": "chat",
                "session_id": "s-ow",
                "message_id": "m-ow-1",
                "occurred_at": now_with_us,
            },
        )
        assert b1.status_code == 200
        body1 = b1.json()
        prompt_block = body1["prompt_block"]
        for fact_key in (
            "time.daypart",
            "conversation_mode",
            "recent_interaction_recency",
            "schedule_norm_relevance",
        ):
            assert fact_key in prompt_block

        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": body1["interaction_id"],
                "raw_body_response": _wrap(
                    "辛苦啦，晚上想吃什么我陪你去。",
                    [
                        {
                            "quote": "今天开会好累，晚点我们一起吃饭吧",
                            "kind": "interpersonal",
                            "status": "settled",
                            "durable": False,
                            "summary": "用户加班后邀约晚饭",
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
        assert c1.status_code == 200 and c1.json()["ok"] is True

        # Read-only OuterInteractionQuantification increments for xiyue, zero for kayla.
        q_xiyue = client.get("/v1/agents/xiyue/interaction-quantification")
        q_kayla = client.get("/v1/agents/kayla/interaction-quantification")
        assert q_xiyue.status_code == 200 and q_kayla.status_code == 200
        qx = q_xiyue.json()
        qk = q_kayla.json()
        assert qx["scope_id"] == "xiyue"
        assert qx["interaction_count"] == 1
        assert 0.0 < qx["recent_activity_score"] <= 1.0
        assert qx["dimensions"]["interactions_24h"] == 1.0
        assert qk["interaction_count"] == 0 and qk["recent_activity_score"] == 0.0

        # Live OW index, HTML panel, overview, states, turns, and causal trace on real DB.
        ow_idx = client.get("/ow")
        assert ow_idx.status_code == 200
        by_id = {entry["agent_id"]: entry for entry in ow_idx.json()["agents"]}
        assert by_id["xiyue"]["panel_url"] == "/ow/xiyue/"
        assert by_id["xiyue"]["overview_url"] == "/ow/xiyue/api/overview"

        assert client.get("/ow/xiyue/").status_code == 200
        overview = client.get("/ow/xiyue/api/overview").json()
        assert overview["state_surface"]["slow_dimensions"] == []
        assert overview["turn_count"] == 1

        states_x = client.get("/ow/xiyue/api/states").json()["states"]
        assert any(s["dimension"] == "agent.affect.excitement" for s in states_x)
        turns_x = client.get("/ow/xiyue/api/turns").json()["turns"]
        assert any(t["interaction_id"] == body1["interaction_id"] for t in turns_x)

        causal = client.get(f"/ow/xiyue/api/turns/{body1['interaction_id']}/causal")
        assert causal.status_code == 200
        assert causal.json()["turn_id"] == body1["interaction_id"]
        assert causal.json()["human_trace"] is not None

        # Cross-agent OW isolation: kayla sees none of xiyue's turns or mutated states.
        assert client.get("/ow/kayla/api/turns").json()["turns"] == []
        assert client.get("/ow/kayla/api/states").json()["states"] == []
    finally:
        pool.close()


def test_cross_process_agent_directory_lock_returns_503_until_released(
    tmp_path: Path,
) -> None:
    """Cross-process OS lock blocks same agent_id with 503 while leaving others 200."""
    storage_root = tmp_path / "agents"
    locked_dir = storage_root / "xiyue"
    src_root = Path(__file__).resolve().parents[2] / "src"
    env = dict(os.environ)
    existing_py_path = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{src_root}{os.pathsep}{existing_py_path}" if existing_py_path else str(src_root)
    )
    holder_script = (
        "import sys; "
        "from mind_runtime.host.process_lock import AgentDirectoryLock; "
        "lock = AgentDirectoryLock(sys.argv[1]); "
        "print('LOCKED', flush=True); "
        "sys.stdin.readline(); "
        "lock.close(); "
        "print('UNLOCKED', flush=True)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(locked_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    pool = MultiAgentRuntimePool(storage_root=storage_root, default_user_id="user")
    try:
        assert proc.stdout is not None and proc.stdin is not None
        ready = proc.stdout.readline().strip()
        assert ready == "LOCKED", proc.stderr.read() if proc.stderr is not None else ""

        client = TestClient(create_app(pool))

        blocked = client.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "hello while locked"},
        )
        assert blocked.status_code == 503
        assert blocked.json()["detail"] == "agent_storage_locked_by_another_process"

        other = client.post(
            "/v1/turns/begin",
            json={"agent_id": "other_agent", "message": "hello other"},
        )
        assert other.status_code == 200

        proc.stdin.write("release\n")
        proc.stdin.flush()
        assert proc.stdout.readline().strip() == "UNLOCKED"
        assert proc.wait(timeout=10) == 0
        assert (locked_dir / ".host-slot.lock").is_file()

        recovered = client.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "hello after release"},
        )
        assert recovered.status_code == 200
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        pool.close()


def test_external_persona_disposition_upgrade_updates_surface_guidance(
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "agents"
    personas_dir = tmp_path / "personas"
    personas_dir.mkdir()

    # Start with default xiyue persona (pinned at v1).
    pool1 = MultiAgentRuntimePool(storage_root=storage_root, default_user_id="user")
    try:
        client1 = TestClient(create_app(pool1))
        b1 = client1.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "嗨"},
        ).json()
        assert "- directness: low" in b1["turn_context_block"]
        client1.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": "嗨呀！",
            },
        )
    finally:
        pool1.close()

    # Now supply an external lively xiyue persona with calibrated behavioral_disposition.
    base_profile = json.loads(
        (storage_root / "xiyue" / "persona_profile.json").read_text(encoding="utf-8")
    )
    base_profile["agent_id"] = "xiyue"
    base_profile["behavioral_disposition"] = {
        "attachment_approach": 0.72,
        "confrontation_readiness": 0.86,
        "expressive_restraint": 0.26,
        "expressive_warmth_bias": 0.86,
    }
    (personas_dir / "xiyue.json").write_text(
        json.dumps(base_profile, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    pool2 = MultiAgentRuntimePool(
        storage_root=storage_root,
        default_user_id="user",
        personas_dir=personas_dir,
    )
    try:
        client2 = TestClient(create_app(pool2))
        b2 = client2.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "今天心情不错"},
        ).json()
        blk = b2["turn_context_block"]
        assert "- directness: moderate" in blk
        assert "- restraint: low" in blk
        assert "- warmth: moderate" in blk or "- warmth: high" in blk
        updated = json.loads(
            (storage_root / "xiyue" / "persona_profile.json").read_text(encoding="utf-8")
        )
        assert updated["profile_version"] == 2
        client2.post(
            "/v1/turns/abort",
            json={"agent_id": "xiyue", "interaction_id": b2["interaction_id"]},
        )
    finally:
        pool2.close()


def test_truespan_v41_async_write_search_and_agent_scoping(tmp_path: Path) -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer

    received: list[tuple[str, dict[str, object]]] = []

    class _TrueSpanMock(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw) if raw else {}
            received.append((self.path, body))
            if self.path == "/v1/memory/add":
                resp = {
                    "status": "committed",
                    "idempotent_hit": False,
                    "engine_mode": "truespan_v41",
                    "window_id": "win-1",
                    "touched_ids": ["sb-1"],
                }
            elif self.path == "/v1/memory/search":
                resp = {
                    "engine_mode": "truespan_v41",
                    "data": [
                        {
                            "id": "sb:sb-1",
                            "text": "Alice周末打算去河滨公园散步",
                            "timestamp": "2026-12-13T00:00:00+00:00",
                        }
                    ],
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            out = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server = HTTPServer(("127.0.0.1", 0), _TrueSpanMock)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "agents",
        default_user_id="jason",
        mr_mem_url=f"http://127.0.0.1:{port}",
        mr_mem_api_mode="truespan_v41",
        mr_mem_compile_profile="companion",
        mr_mem_agents=frozenset({"xiyue"}),
        mr_mem_async_write=True,
    )
    try:
        client = TestClient(create_app(pool))
        # 1. Xiyue turn -> searches TrueSpan and commits via async outbox
        b1 = client.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "这周末想去河滨公园走走"},
        ).json()
        assert "河滨公园散步" in b1["turn_context_block"]
        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": "好呀，周末一起去河滨公园转转！",
            },
        ).json()
        assert c1["ok"] is True
        assert c1["memory_sync_status"] == "queued"

        # Wait briefly for background outbox drain to finish
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st = client.get("/v1/agents/xiyue/status").json()
            if st["memory_sync"]["synced"] >= 1:
                break
            time.sleep(0.05)
        st = client.get("/v1/agents/xiyue/status").json()
        assert st["memory_sync"]["synced"] == 1
        assert st["memory_sync"]["pending"] == 0

        adds = [body for path, body in received if path == "/v1/memory/add"]
        assert len(adds) == 1
        assert adds[0]["compile_profile"] == "companion"
        msgs = adds[0]["messages"]
        assert isinstance(msgs, list) and len(msgs) == 2
        assert isinstance(msgs[0]["timestamp"], str) and "T" in msgs[0]["timestamp"]

        # 2. Kayla is excluded by mr_mem_agents -> zero calls to TrueSpan
        before_kayla = len(received)
        bk = client.post(
            "/v1/turns/begin",
            json={"agent_id": "kayla", "message": "hello kayla"},
        ).json()
        ck = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "kayla",
                "interaction_id": bk["interaction_id"],
                "raw_body_response": "hi!",
            },
        ).json()
        assert ck["ok"] is True
        assert ck["memory_sync_status"] == "disabled"
        assert len(received) == before_kayla
    finally:
        pool.close()
        server.shutdown()
        server.server_close()


def test_v031_merge_seam_truespan_v41_persona_v2_silent_gate_and_restart_stub(
    tmp_path: Path,
) -> None:
    """Verify v0.3.1 merge seam: truespan_v41, agent scope, async write, persona v2, restart."""
    received: list[tuple[str, dict[str, object]]] = []

    class _TrueSpanMock(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw) if raw else {}
            received.append((self.path, body))
            if self.path == "/v1/memory/add":
                resp: dict[str, object] = {
                    "status": "committed",
                    "idempotent_hit": False,
                    "engine_mode": "truespan_v41",
                    "window_id": "win-v031",
                    "touched_ids": ["sb-v031"],
                }
            elif self.path == "/v1/memory/search":
                resp = {"engine_mode": "truespan_v41", "data": []}
            else:
                self.send_response(404)
                self.end_headers()
                return
            out = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server = HTTPServer(("127.0.0.1", 0), _TrueSpanMock)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    storage_root = tmp_path / "agents"
    personas_dir = tmp_path / "personas"
    personas_dir.mkdir()
    xiyue_persona: dict[str, Any] = {
        "agent_id": "xiyue",
        "persona_id": "xiyue_v0",
        "schema_version": 2,
        "profile_version": 2,
        "dimensions": [
            {
                "dimension": "agent.affect.longing",
                "initial_value": 0.32,
                "baseline": 0.62,
                "floor": 0.0,
                "ceiling": 1.0,
                "sensitivity": 0.85,
                "recovery_rate": 0.06,
            },
            {
                "dimension": "agent.affect.curiosity",
                "initial_value": 0.22,
                "baseline": 0.22,
                "floor": 0.0,
                "ceiling": 1.0,
                "sensitivity": 0.85,
                "recovery_rate": 0.06,
            },
        ],
        "behavioral_disposition": {
            "attachment_approach": 0.72,
            "confrontation_readiness": 0.86,
            "expressive_restraint": 0.26,
            "expressive_warmth_bias": 0.86,
        },
    }
    (personas_dir / "xiyue.json").write_text(
        json.dumps(xiyue_persona, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    def _make_pool() -> MultiAgentRuntimePool:
        return MultiAgentRuntimePool(
            storage_root=storage_root,
            default_user_id="jason",
            personas_dir=personas_dir,
            mr_mem_url=f"http://127.0.0.1:{port}",
            mr_mem_api_mode="truespan_v41",
            mr_mem_compile_profile="companion",
            mr_mem_agents=frozenset({"xiyue"}),
            mr_mem_async_write=True,
        )

    wake_id: str
    pool1 = _make_pool()
    try:
        client1 = TestClient(create_app(pool1))
        b1 = client1.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "刚聊完舒服多了，这周末去河滨公园散步吧",
                "session_id": "s-v031",
                "occurred_at": "2026-12-08T02:00:00+00:00",
            },
        ).json()
        assert "- directness: moderate" in b1["turn_context_block"]
        assert "- restraint: low" in b1["turn_context_block"]

        # Default silent gate: inspiration worker & inline engine remain disabled without opt-in env
        slot1 = pool1.get_slot("xiyue")
        assert slot1.truespan_inline_engine is None
        assert slot1.truespan_inspiration_worker is None

        c1 = client1.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": "好呀，周末一起去河滨公园散步。",
            },
        ).json()
        assert c1["ok"] is True
        assert c1["memory_sync_status"] == "queued"

        # Wait for async outbox drain
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            h = client1.get("/health").json()
            if (
                "xiyue" in h["agent_status"]
                and h["agent_status"]["xiyue"]["pending_memory_sync_count"] == 0
                and any(path == "/v1/memory/add" for path, _ in received)
            ):
                break
            time.sleep(0.05)

        # Kayla stays isolated from TrueSpan HTTP calls
        before_kayla = len(received)
        bk = client1.post(
            "/v1/turns/begin",
            json={"agent_id": "kayla", "message": "hi kayla"},
        ).json()
        ck = client1.post(
            "/v1/turns/commit",
            json={
                "agent_id": "kayla",
                "interaction_id": bk["interaction_id"],
                "raw_body_response": "hello there.",
            },
        ).json()
        assert ck["ok"] is True
        assert ck["memory_sync_status"] == "disabled"
        assert len(received) == before_kayla
        assert not any("/inspirations/" in path for path, _ in received)

        health1 = client1.get("/health").json()
        assert health1["status"] == "ok"
        assert health1["body_semantic_ir"] is True
        assert health1["memory_mode"] == "http"
        assert set(health1["agents"]) >= {"kayla", "xiyue"}
        assert health1["agent_status"]["xiyue"]["active_turn"] is False
        assert health1["agent_status"]["xiyue"]["pending_memory_sync_count"] == 0

        # Create a proactive wake authorization stub right before simulated restart
        r_tick = client1.post(
            "/v1/ticks",
            json={"agent_id": "xiyue", "now": "2026-12-09T12:00:00+00:00"},
        )
        assert r_tick.status_code == 200
        wake = r_tick.json()["wake"]
        assert wake is not None
        wake_id = wake["wake_id"]
        r_pbegin = client1.post(
            "/v1/proactive/begin",
            json={"agent_id": "xiyue", "wake": wake},
        )
        assert r_pbegin.status_code == 200
        r_pguard = client1.post(
            "/v1/proactive/guard",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "raw_body_response": "这周末去河滨公园的话记得带件薄外套呀。",
            },
        )
        assert r_pguard.status_code == 200, r_pguard.text
        assert r_pguard.json()["ok"] is True
    finally:
        pool1.close()

    # Simulated restart: settle persisted proactive stub & confirm persona_version remains 2
    pool2 = _make_pool()
    try:
        client2 = TestClient(create_app(pool2))
        r_pabort = client2.post(
            "/v1/proactive/abort",
            json={"agent_id": "xiyue", "wake_id": wake_id, "reason": "restart_recovery_check"},
        )
        assert r_pabort.status_code == 200, r_pabort.text
        slot2 = pool2.get_slot("xiyue")
        auth_row = slot2.run(lambda: slot2.proactive_ledger.get_authorization(wake_id))
        assert auth_row is not None and auth_row["status"] == "aborted"
        persisted_persona = json.loads(
            (storage_root / "xiyue" / "persona_profile.json").read_text(encoding="utf-8")
        )
        assert persisted_persona["profile_version"] == 2
        assert not any("/inspirations/" in path for path, _ in received)
    finally:
        pool2.close()
        server.shutdown()
        server.server_close()


def test_outer_interaction_quantification_historical_baseline_merges_without_double_counting(
    tmp_path: Path,
) -> None:
    """Historical baseline merges cumulative stats read-only without affecting 7d decay."""
    from datetime import UTC, datetime

    from mind_runtime.contracts import Interaction, InteractionStatus, Scope, ScopeDomain
    from mind_runtime.facts.persistence import SqliteFactBackend
    from mind_runtime.host.interaction_quantification import (
        compute_outer_interaction_quantification,
    )

    backend = SqliteFactBackend(tmp_path / "facts.sqlite")
    scope = Scope(domain=ScopeDomain.AGENT, agent_id="xiyue", persona_id="xiyue")
    # Overlap day (2026-11-29 Shanghai) after cutoff + recent live turn (2026-12-13 Shanghai)
    backend.save_interaction(
        Interaction(
            interaction_id="ix-cutoff-day",
            scope=scope,
            channel="telegram",
            session_id="sess-1",
            turn_id="t-1",
            started_at=datetime(2026, 11, 29, 6, 0, tzinfo=UTC),
            committed_at=datetime(2026, 11, 29, 6, 1, tzinfo=UTC),
            status=InteractionStatus.COMMITTED,
        )
    )
    backend.save_interaction(
        Interaction(
            interaction_id="ix-recent",
            scope=scope,
            channel="telegram",
            session_id="sess-1",
            turn_id="t-2",
            started_at=datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
            committed_at=datetime(2026, 12, 13, 12, 1, tzinfo=UTC),
            status=InteractionStatus.COMMITTED,
        )
    )
    now = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)

    no_base = compute_outer_interaction_quantification(backend, scope_id="xiyue", now=now)
    no_base_dims = dict(no_base.dimensions)
    assert set(no_base_dims) == {
        "window_days",
        "total_interactions",
        "interactions_24h",
        "hours_since_last",
    }
    assert no_base_dims["total_interactions"] == 2.0
    assert no_base.interaction_count == 1

    baseline = {
        "prior_interactions": 6721,
        "prior_active_days": 131,
        "prior_last_active_day": "2026-11-29",
        "first_interaction_at": "2026-06-04T19:36:14.826810+00:00",
        "cutoff_at": "2026-11-29T05:34:00.153661+00:00",
    }
    with_base = compute_outer_interaction_quantification(
        backend,
        scope_id="xiyue",
        now=now,
        historical_baseline=baseline,
        timezone_name="Asia/Shanghai",
    )
    dims = dict(with_base.dimensions)
    assert with_base.interaction_count == no_base.interaction_count == 1
    assert with_base.recent_activity_score == no_base.recent_activity_score
    assert dims["total_interactions"] == 6723.0
    assert dims["live_interactions"] == 2.0
    assert dims["historical_interactions"] == 6721.0
    # 131 prior + 2 live days (2026-11-29, 2026-12-13) - 1 overlap (2026-11-29) = 132
    assert dims["active_days"] == 132.0
    # 2026-06-05 -> 2026-12-13 inclusive in Asia/Shanghai = 192 days
    assert dims["companion_days"] == 192.0


def test_http_interaction_quantification_reads_optional_baseline_file(
    tmp_path: Path,
) -> None:
    """GET /interaction-quantification reads <agent_dir>/interaction_baseline.json read-only."""
    storage_root = tmp_path / "agents"
    xiyue_dir = storage_root / "xiyue"
    xiyue_dir.mkdir(parents=True, exist_ok=True)
    (xiyue_dir / "interaction_baseline.json").write_text(
        json.dumps(
            {
                "prior_interactions": 6721,
                "prior_active_days": 131,
                "prior_last_active_day": "2026-11-29",
                "first_interaction_at": "2026-06-04T19:36:14.826810+00:00",
                "cutoff_at": "2026-11-29T05:34:00.153661+00:00",
            }
        ),
        encoding="utf-8",
    )

    pool = MultiAgentRuntimePool(storage_root=storage_root, default_user_id="jason")
    try:
        client = TestClient(create_app(pool))
        b1 = client.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "今晚吃点好的"},
        ).json()
        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": "好呀，想吃什么？",
            },
        ).json()
        assert c1["ok"] is True

        qx = client.get("/v1/agents/xiyue/interaction-quantification").json()
        qk = client.get("/v1/agents/kayla/interaction-quantification").json()

        assert qx["interaction_count"] == 1
        assert qx["first_interaction_at"] == "2026-06-04T19:36:14.826810+00:00"
        assert qx["dimensions"]["total_interactions"] == 6722.0
        assert qx["dimensions"]["historical_interactions"] == 6721.0
        assert qx["dimensions"]["live_interactions"] == 1.0
        assert qx["dimensions"]["active_days"] >= 131.0
        assert qx["dimensions"]["companion_days"] >= 1.0

        assert "first_interaction_at" not in qk
        assert "historical_interactions" not in qk["dimensions"]
        assert qk["dimensions"]["total_interactions"] == 0.0

        # Strictly read-only: OW slow_dimensions remain untouched.
        overview = client.get("/ow/xiyue/api/overview").json()
        assert overview["state_surface"]["slow_dimensions"] == []

        # OW visual quantification endpoint returns smooth score, tier, and 7-day bars.
        ow_iq = client.get("/ow/xiyue/api/interaction-quantification")
        assert ow_iq.status_code == 200
        ow_iq_data = ow_iq.json()
        assert 0.0 < ow_iq_data["recent_activity_score"] < 0.5
        assert ow_iq_data["activity_tier"] in {"light", "steady", "warm", "vivid"}
        assert isinstance(ow_iq_data["activity_label_zh"], str) and ow_iq_data["activity_label_zh"]
        assert len(ow_iq_data["daily_counts_7d"]) == 7
        assert sum(d["count"] for d in ow_iq_data["daily_counts_7d"]) >= 1
    finally:
        pool.close()


def test_xiyue_fast_state_persists_across_minutes_and_emits_mood_tone(
    tmp_path: Path,
) -> None:
    """Calibrated recovery_rate + impulse scale carry affect across 10m turns into [MOOD_TONE]."""
    from mind_runtime.expression.renderer import DeterministicContextRenderer

    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="jason")
    try:
        client = TestClient(create_app(pool))
        # Turn 1 at T0: warm closeness turn
        b1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "今晚想带你去江边吃好吃的",
                "occurred_at": "2026-12-13T12:00:00+00:00",
            },
        ).json()
        warm_ir = json.dumps(
            {
                "schema_version": "semantic_ir_v1",
                "units": [
                    {
                        "quote": "今晚想带你去江边吃好吃的",
                        "kind": "interpersonal",
                        "status": "settled",
                        "durable": False,
                        "summary": "约江边晚饭",
                        "relational_signal": {
                            "polarity": "warm",
                            "intensity": "high",
                            "facet": "closeness",
                        },
                    }
                ],
            },
            ensure_ascii=False,
        )
        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": f"太开心了！\n<mr_ir>{warm_ir}</mr_ir>",
            },
        ).json()
        assert c1["ok"] is True

        # Turn 2 at T0 + 2 hours: with 4h–24h half-lives, excitement & warmth persist cleanly!
        b2 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "还想顺路看个夜景",
                "occurred_at": "2026-12-13T14:00:00+00:00",
            },
        ).json()
        ctx2 = b2["turn_context_block"]
        assert "[MOOD_TONE]" in ctx2
        assert "- mood_shift:" in ctx2
        assert b2["behavior_signals"]["cooling_off"] is False
        assert b2["behavior_signals"]["prefer_voice"] is True
        assert DeterministicContextRenderer.verify_provider_information_isolation(ctx2) is True

        # Private reflection endpoint accepts offline reflection cleanly
        ref = client.post(
            "/v1/agents/xiyue/reflection",
            json={"text": "刚刚有点小失落，歇一会儿就好。", "mood_tag": "sadness"},
        )
        assert ref.status_code == 200
        assert ref.json()["ok"] is True
    finally:
        pool.close()


def test_anger_cooling_off_suppresses_proactive_wake_in_ticks(tmp_path: Path) -> None:
    """Elevated anger/irritation triggers cooling_off and suppresses proactive wakes."""
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="jason")
    try:
        client = TestClient(create_app(pool))
        # Drive anger well above baseline (+0.22+) via boundary rupture commit
        b1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "你别管我了，真烦",
                "occurred_at": "2026-12-13T04:00:00+00:00",
            },
        ).json()
        rupture_ir = json.dumps(
            {
                "schema_version": "semantic_ir_v1",
                "units": [
                    {
                        "quote": "你别管我了，真烦",
                        "kind": "interpersonal",
                        "status": "settled",
                        "durable": False,
                        "summary": "情绪摩擦与边界冲突",
                        "relational_signal": {
                            "polarity": "rupture",
                            "intensity": "high",
                            "facet": "boundary",
                        },
                    }
                ],
            },
            ensure_ascii=False,
        )
        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": f"好，那我先安静一会儿。\n<mr_ir>{rupture_ir}</mr_ir>",
            },
        ).json()
        assert c1["ok"] is True

        # Tick 1 hour later (13:00 Asia/Shanghai, daytime): cooling_off suppresses proactive wake!
        tick = client.post(
            "/v1/ticks",
            json={"agent_id": "xiyue", "now": "2026-12-13T05:00:00+00:00"},
        ).json()
        assert tick["ok"] is True
        assert tick["behavior_signals"]["cooling_off"] is True
        assert tick["behavior_signals"]["prefer_voice"] is False
        assert tick["behavior_signals"]["cadence_style"] == "restrained_brief"
        assert tick["wake"] is None
    finally:
        pool.close()


def test_intimate_pulse_updates_affect_and_ow_without_leaking_to_memory(
    tmp_path: Path,
) -> None:
    """POST /v1/agents/{id}/intimate-pulse drives affect + FactBackend without MR-Mem leak."""
    from mind_runtime.expression.renderer import DeterministicContextRenderer

    base_ts = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="jason")
    try:
        client = TestClient(create_app(pool))
        pulse = client.post(
            "/v1/agents/xiyue/intimate-pulse",
            json={
                "intensity": "high",
                "tone": "warm_tender",
                "turns": 8,
                "duration_min": 18,
                "afterglow_note": "刚才那段独处很粘人，心里还暖着。",
                "occurred_at": base_ts.isoformat(),
            },
        )
        assert pulse.status_code == 200
        body = pulse.json()
        assert body["ok"] is True
        assert body["applied"] is True
        assert body["memory_sync_status"] == "isolated_skipped"
        assert body["affect_deltas"]["agent.affect.closeness_craving"] > 0
        assert body["affect_deltas"]["agent.affect.excitement"] > 0
        assert body["affect_deltas"]["agent.affect.longing"] < 0

        # Interaction quantification reflects the sanitized session count
        quant = client.get("/v1/agents/xiyue/interaction-quantification").json()
        assert quant["interaction_count"] >= 1
        assert quant["dimensions"]["total_interactions"] >= 1

        # Next main turn receives the warm mood shift but NEVER receives intimate prose in [HISTORY]
        b_next = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "喝口水歇会儿",
                "occurred_at": (base_ts + timedelta(minutes=5)).isoformat(),
            },
        ).json()
        ctx = b_next["turn_context_block"]
        assert "刚才那段独处很粘人" not in ctx
        assert "[私密陪伴" not in ctx
        assert "[MOOD_TONE]" in ctx
        assert DeterministicContextRenderer.verify_provider_information_isolation(ctx) is True
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "xiyue", "interaction_id": b_next["interaction_id"]},
        )

        # abrupt_stop downgrades effective intensity to low
        abrupt = client.post(
            "/v1/agents/xiyue/intimate-pulse",
            json={
                "intensity": "high",
                "tone": "abrupt_stop",
                "turns": 2,
                "occurred_at": (base_ts + timedelta(minutes=10)).isoformat(),
            },
        )
        assert abrupt.status_code == 200
        assert abrupt.json()["intensity"] == "low"

        # OW static asset serving via _forward_to_ow_app must not deadlock Starlette FileResponse
        css = client.get("/ow/xiyue/static/style.css?v=20261214")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        assert len(css.text) > 500
    finally:
        pool.close()


def test_rejected_422_and_400_requests_never_materialize_agent_slot(tmp_path: Path) -> None:
    storage_root = tmp_path / "agents"
    pool = MultiAgentRuntimePool(storage_root=storage_root, max_agents=2)
    app = create_app(pool, bearer_token="tok-secret")
    headers = {"Authorization": "Bearer tok-secret"}
    client = TestClient(app)
    try:
        # 422 on malformed body / invalid query param must not allocate agent slot
        r422_body = client.post(
            "/v1/agents/unseen_422_body/memory/write",
            headers=headers,
            json={"occurred_at": "not-a-date"},
        )
        assert r422_body.status_code == 422

        r422_query = client.get(
            "/v1/agents/unseen_422_query/interaction-quantification?window_days=999",
            headers=headers,
        )
        assert r422_query.status_code == 422

        # 400 pre-slot validations must not allocate agent slot either
        r400_write = client.post(
            "/v1/agents/unseen_400_write/memory/write",
            headers=headers,
            json={"summary": "   "},
        )
        assert r400_write.status_code == 400

        r400_begin = client.post(
            "/v1/turns/begin",
            headers=headers,
            json={
                "agent_id": "unseen_400_begin",
                "message": "hi",
                "occurred_at": "2026-12-20T10:00:00",
            },
        )
        assert r400_begin.status_code == 400

        r400_guard = client.post(
            "/v1/proactive/guard",
            headers=headers,
            json={
                "agent_id": "unseen_400_guard",
                "wake_id": "w1",
                "raw_body_response": "   ",
            },
        )
        assert r400_guard.status_code == 400

        r400_reflect = client.post(
            "/v1/agents/unseen_400_reflect/reflection",
            headers=headers,
            json={"text": "   "},
        )
        assert r400_reflect.status_code == 400

        assert list(pool.agent_ids()) == []
        for aid in (
            "unseen_422_body",
            "unseen_422_query",
            "unseen_400_write",
            "unseen_400_begin",
            "unseen_400_guard",
            "unseen_400_reflect",
        ):
            assert not (storage_root / aid).exists()
    finally:
        pool.close()


def test_p1_mood_recall_dream_mode_and_non_canonical_reflection(
    tmp_path: Path,
) -> None:
    """P1 seams: TrueSpan mood recall keys, DREAM forwarding, and non-canonical reflection."""
    from datetime import UTC, datetime

    from mind_runtime.cognition.modes import CognitiveMode
    from mind_runtime.host.http_server import _recall_mood_memories
    from mind_runtime.integrations.truespan_inspiration import (
        TrueSpanInspirationBackgroundWorker,
    )

    # 1. TrueSpanInspirationBackgroundWorker honors CognitiveMode.DREAM (never hardcoded daydream)
    seen_modes: list[str] = []

    class _FakePort:
        def discover_sleep(self, *, mode: str, now: datetime) -> dict[str, Any]:
            seen_modes.append(mode)
            return {
                "inspiration_report": {
                    "new_active_sbs": 1,
                    "discovered_materials": 0,
                    "pending_materials": 0,
                }
            }

    worker = TrueSpanInspirationBackgroundWorker(
        _FakePort(),  # type: ignore[arg-type]
        tick_refresh_mode="throttled_daydream",
        daydream_cooldown_minutes=1,
    )
    rep = worker.refresh(mode=CognitiveMode.DREAM, now=datetime(2026, 12, 23, 1, 0, tzinfo=UTC))
    assert rep.refreshed is True
    assert seen_modes == ["dream"]

    # 2. _recall_mood_memories parses TrueSpan `data`/`summaries` and respects `abstained`
    class _FakeClient:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        def search(self, query: str, *, top_k: int = 4) -> dict[str, Any]:
            return self.payload

    class _FakeSlot:
        agent_id = "xiyue"
        truespan_inline_engine = None

        def __init__(self, payload: dict[str, Any]) -> None:
            self.mr_mem_client = _FakeClient(payload)

    snips = _recall_mood_memories(
        _FakeSlot({"data": [{"text": "周末一起逛了旧书店"}], "summaries": []}),  # type: ignore[arg-type]
        "warm_memories",
    )
    assert snips == ["周末一起逛了旧书店"]
    assert (
        _recall_mood_memories(
            _FakeSlot({"abstained": True, "data": [{"text": "应忽略"}]}),  # type: ignore[arg-type]
            "warm_memories",
        )
        == []
    )

    # 3. Reflection writes strictly to non-canonical trace (0 outbox canonical enqueue)
    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "p1_reflect",
        default_user_id="jason",
        mr_mem_in_process=False,
    )
    try:
        client = TestClient(create_app(pool))
        slot = pool.get_slot("xiyue")
        ref = client.post(
            "/v1/agents/xiyue/reflection",
            json={"text": "静下心来想了一会儿，不该写进事实记忆。", "mood_tag": "calm"},
        )
        assert ref.status_code == 200
        assert ref.json()["status"] == "recorded_non_canonical"
        assert slot.memory_sync_outbox.pending_count() == 0
    finally:
        pool.close()


def test_p1_inproc_truespan_single_search_piggyback_and_purge(
    tmp_path: Path,
) -> None:
    """P1 seams requiring optional mr_mem_aml: single-search piggyback and in-process purge."""
    pytest.importorskip("mr_mem_aml.server")

    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "p1_mr",
        default_user_id="jason",
        mr_mem_in_process=True,
        truespan_inspiration_enabled=True,
    )
    try:
        client = TestClient(create_app(pool))
        slot = pool.get_slot("xiyue")
        assert slot.truespan_inline_engine is not None

        # Spy on TrueSpan service.search calls to assert single search + piggyback flag
        search_payloads: list[dict[str, Any]] = []
        orig_search = slot.truespan_inline_engine._service.search

        def _spy_search(payload: dict[str, Any]) -> dict[str, Any]:
            search_payloads.append(dict(payload))
            return orig_search(payload)

        slot.truespan_inline_engine._service.search = _spy_search

        b_res = client.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "session_id": "s_p1", "message": "今天感觉怎么样？"},
        )
        assert b_res.status_code == 200
        assert len(search_payloads) == 1
        assert search_payloads[0].get("include_inspiration_piggyback") is True

        # In-process TrueSpan purge returns 200 (not 503 mr_mem_disabled)
        p_res = client.post(
            "/v1/agents/xiyue/memory/purge",
            json={"session_id": "s_p1"},
        )
        assert p_res.status_code == 200
        assert p_res.json()["ok"] is True
    finally:
        pool.close()


