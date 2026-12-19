"""Dual-repo E2E tests: Mind-Runtime proactive wakeup consuming TrueSpan SQLiteInspirationStore.

Runs a REAL MR-Mem TrueSpan v4.3 HTTP server (`TenantTrueSpanPool(tenant_isolation='per_user')`)
against a REAL Mind-Runtime FastAPI `MultiAgentRuntimePool` (`TestClient`), covering all 8
scenarios and gates G1-G4 with zero mocks on the integration seam.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mind_runtime.cognition.modes import CognitiveMode
from mind_runtime.contracts import AffectiveDimensionProfile
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.expression.guards import (
    DeterministicExpressionGuardChain,
    ExpressionGuardConfig,
    TemporalConflictRule,
)
from mind_runtime.expression.renderer import DeterministicContextRenderer
from mind_runtime.host.http_server import (
    MultiAgentRuntimePool,
    create_app,
    xiyue_v0_profile,
)
from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.integrations.truespan_inspiration import (
    TrueSpanInspirationBackgroundWorker,
)

pytest.importorskip("mr_mem_aml.server")
pytest.importorskip("mr_mem_aml.truespan.inspiration_trigger")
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


def _make_persona(
    persona_id: str,
    *,
    curiosity: float = 0.22,
    sharing_urge: float = 0.20,
    longing: float = 0.30,
) -> PersonaProfile:
    base = xiyue_v0_profile()
    dims: list[AffectiveDimensionProfile] = []
    for d in base.dimensions:
        if d.dimension == "agent.affect.curiosity":
            dims.append(replace(d, initial_value=curiosity, baseline=curiosity))
        elif d.dimension == "agent.affect.sharing_urge":
            dims.append(replace(d, initial_value=sharing_urge, baseline=sharing_urge))
        elif d.dimension == "agent.affect.longing":
            dims.append(replace(d, initial_value=longing, baseline=longing))
        else:
            dims.append(d)
    return PersonaProfile(persona_id=persona_id, dimensions=tuple(dims))


def _offline_test_sleep_llm(prompt: str) -> str:
    """Deterministic offline sleep LLM stub for E2E tests under MR-Mem v0.4.6 BP-03 fail-closed."""
    cids = list(dict.fromkeys(re.findall(r"\b(C\d+)\b", prompt)))
    if cids and "cand_id" in prompt:
        return json.dumps(
            [
                {
                    "cand_id": cid,
                    "verdict": "ACCEPT",
                    "content": "两次排查均指向异步回执漏记，可用独立持久化校验守卫提前拦截。",
                    "reason": "offline_e2e_test_accept",
                }
                for cid in cids
            ],
            ensure_ascii=False,
        )
    return "[]"


@contextmanager
def _live_truespan_server(
    tmp_path: Path,
    *,
    scoped_tokens: dict[str, dict[str, Any]] | None = None,
    compile_fn: Any = None,
    sleep_llm_fn: Any = None,
) -> Iterator[tuple[str, Any]]:
    from mr_mem_aml.server import _Server, make_handler
    from mr_mem_aml.truespan.runtime_modes import local_ngram_encode
    from mr_mem_aml.truespan.security import PrincipalAuthPolicy
    from mr_mem_aml.truespan.tenant_pool import TenantTrueSpanPool

    pool = TenantTrueSpanPool(
        data_dir=tmp_path / "mrmem_data",
        tenant_isolation="per_user",
        compile_profile="work",
        encode_fn=lambda texts: local_ngram_encode(texts, dim=256),
        compile_fn=compile_fn,
        sleep_llm_fn=sleep_llm_fn,
        sleep_llm_model="offline-test-sleep-llm" if sleep_llm_fn is not None else None,
        enable_audit=True,
    )
    auth = (
        PrincipalAuthPolicy(scoped_tokens=scoped_tokens, host="127.0.0.1")
        if scoped_tokens is not None
        else PrincipalAuthPolicy(host="127.0.0.1")
    )
    server = _Server(
        ("127.0.0.1", 0),
        make_handler(None, None, truespan_service=pool, auth_policy=auth),
    )
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        yield base_url, pool
    finally:
        server.shutdown()
        server.server_close()
        pool.close()


def _seed_sb_and_inspiration(
    truespan_pool: Any,
    *,
    user_id: str,
    material_id: str,
    content: str,
    sb_text: str = "确认网关重试队列与告警模块采用独立超时控制契约",
    session_id: str = "seed_s1",
    priority_score: float = 0.92,
) -> None:
    from mr_mem_aml.truespan.inspiration_trigger import (
        TRIGGER_CROSS_DOMAIN,
        InspirationRecord,
        compute_pairwise_root_signature,
        sanitize_inspiration_content,
    )

    truespan_pool.add(
        {
            "user_id": user_id,
            "session_id": session_id,
            "request_id": f"seed-{user_id}-{material_id}",
            "messages": [
                {
                    "role": "user",
                    "content": sb_text,
                    "timestamp": "2026-08-01T10:00:00Z",
                }
            ],
            "inline_proposal": {
                "v": 1,
                "items": [{"action": "new", "anchors": ["user"], "text": sb_text}],
            },
        }
    )
    with truespan_pool.lease(user_id) as svc:
        sb_id = svc.runtime.store.blocks[-1].global_id
        svc.get_inspiration_store().insert_material(
            InspirationRecord(
                material_id=material_id,
                pair_sig=compute_pairwise_root_signature(TRIGGER_CROSS_DOMAIN, sb_id, sb_id),
                trigger_kind=TRIGGER_CROSS_DOMAIN,
                content=sanitize_inspiration_content(content),
                support_sb_ids=(sb_id,),
                created_at="2026-08-02T00:00:00Z",
                expires_at="2099-12-31T23:59:59Z",
                status="PENDING",
                priority_score=priority_score,
            )
        )


def _table_counts(truespan_pool: Any, user_id: str) -> tuple[int, int]:
    from mr_mem_aml.truespan.tenant_pool import tenant_sqlite_path

    db_path = tenant_sqlite_path(truespan_pool.data_dir, user_id)
    with sqlite3.connect(str(db_path)) as conn:
        spans_n = int(conn.execute("SELECT COUNT(1) FROM spans").fetchone()[0])
        sbs_n = int(conn.execute("SELECT COUNT(1) FROM semantic_blocks").fetchone()[0])
    return spans_n, sbs_n


def _get_material_row(truespan_pool: Any, user_id: str, material_id: str) -> Any:
    with truespan_pool.lease(user_id) as svc:
        return svc.get_inspiration_store().get_material(material_id)


def _post_json(
    url: str,
    body: dict[str, Any],
    *,
    bearer: str | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Scenario 1: Permission order, anti-spam DEFER, reach_out isolation, ALLOW render
# ---------------------------------------------------------------------------


def test_e2e_scenario1_permission_order_and_rule_isolation(tmp_path: Path) -> None:
    llm_calls: list[str] = []

    def _forbidden_llm(prompt: str) -> str:
        llm_calls.append(prompt)
        raise AssertionError("queue_only ticks must trigger 0 LLM calls")

    with _live_truespan_server(tmp_path, compile_fn=_forbidden_llm) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue_longing",
            material_id="insp_s1_reach",
            content="旧网关与异步队列在重试退避上存在结构呼应，可顺带核查超时策略。",
        )
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue_curious",
            material_id="insp_s1_inquiry",
            content="回调验签与缓存失效路径存在同构边界条件，建议核查是否缺统一守卫。",
        )
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue_share",
            material_id="insp_s1_share",
            content="多场会话反复出现状态迁移未闭环现象，可探讨抽象公共校验守卫。",
        )

        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="user",
            mr_mem_url=base_url,
            truespan_inspiration_enabled=True,
            persona_by_agent={
                "xiyue_longing": _make_persona(
                    "xiyue_longing_v0", curiosity=0.12, sharing_urge=0.12, longing=0.72
                ),
                "xiyue_curious": _make_persona(
                    "xiyue_curious_v0", curiosity=0.84, sharing_urge=0.15, longing=0.22
                ),
                "xiyue_share": _make_persona(
                    "xiyue_share_v0", curiosity=0.15, sharing_urge=0.84, longing=0.22
                ),
            },
        )
        try:
            client = TestClient(create_app(pool))
            t0 = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)  # 10:00 Asia/Shanghai

            # 1a. Active conversation DEFER -> 0 reservations
            b1 = client.post(
                "/v1/turns/begin",
                json={
                    "agent_id": "xiyue_curious",
                    "message": "我们先核对一下今天部署清单。",
                    "channel": "chat",
                    "session_id": "s1",
                    "message_id": "m1",
                    "occurred_at": t0.isoformat(),
                },
            )
            assert b1.status_code == 200
            c1 = client.post(
                "/v1/turns/commit",
                json={
                    "agent_id": "xiyue_curious",
                    "interaction_id": b1.json()["interaction_id"],
                    "raw_body_response": (
                        "好的，已记下部署核对事项。\n"
                        '<mr_mem_proposal>{"v":1,"items":[{"action":"new","anchors":["user"],'
                        '"text":"开始核对今日线上服务部署清单与回滚检查步骤"}]}</mr_mem_proposal>'
                    ),
                },
            )
            assert c1.status_code == 200 and c1.json()["ok"] is True
            assert len(llm_calls) == 0

            tk_active = client.post(
                "/v1/ticks",
                json={"agent_id": "xiyue_curious", "now": (t0 + timedelta(minutes=5)).isoformat()},
            ).json()
            assert tk_active["wake"] is None
            assert "active_conversation" in str(tk_active["deferred_reasons"])
            rec_cur = _get_material_row(ts_pool, "user:xiyue_curious", "insp_s1_inquiry")
            assert rec_cur is not None and rec_cur.status == "PENDING"

            # 1b. Quiet hours (02:30 Asia/Shanghai) DEFER -> 0 reservations
            tk_quiet = client.post(
                "/v1/ticks",
                json={
                    "agent_id": "xiyue_curious",
                    "now": datetime(2026, 12, 8, 18, 30, tzinfo=UTC).isoformat(),
                },
            ).json()
            assert tk_quiet["wake"] is None
            assert "quiet_hours" in str(tk_quiet["deferred_reasons"])
            rec_cur2 = _get_material_row(ts_pool, "user:xiyue_curious", "insp_s1_inquiry")
            assert rec_cur2 is not None and rec_cur2.status == "PENDING"

            # 1c. reach_out (minimum_initiative=None) ALLOW -> MUST NOT reserve inspiration!
            t_day = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)  # 12:00 Asia/Shanghai
            tk_reach = client.post(
                "/v1/ticks",
                json={"agent_id": "xiyue_longing", "now": t_day.isoformat()},
            ).json()
            assert tk_reach["allowed"] == 1 and isinstance(tk_reach["wake"], dict)
            assert tk_reach["wake"]["action_type"] == "proactive_message"
            rec_reach = _get_material_row(ts_pool, "user:xiyue_longing", "insp_s1_reach")
            assert rec_reach is not None and rec_reach.status == "PENDING"
            assert rec_reach.reserved_wake_id is None

            # 1d. proactive_inquiry & spontaneous_share ALLOW -> reserve 1 & render clean envelope
            for aid, mat_id, expected_action, expected_phrase in (
                (
                    "xiyue_curious",
                    "insp_s1_inquiry",
                    "proactive_question",
                    "回调验签与缓存失效路径",
                ),
                (
                    "xiyue_share",
                    "insp_s1_share",
                    "proactive_share",
                    "多场会话反复出现状态迁移未闭环",
                ),
            ):
                tk_ok = client.post(
                    "/v1/ticks",
                    json={"agent_id": aid, "now": t_day.isoformat()},
                ).json()
                wake = tk_ok["wake"]
                assert tk_ok["allowed"] == 1 and isinstance(wake, dict)
                assert wake["action_type"] == expected_action

                rec_res = _get_material_row(ts_pool, f"user:{aid}", mat_id)
                assert rec_res is not None
                assert rec_res.status == "RESERVED"
                assert rec_res.reserved_wake_id == wake["wake_id"]

                pb = client.post("/v1/proactive/begin", json={"agent_id": aid, "wake": wake})
                assert pb.status_code == 200
                ctx_block = pb.json()["turn_context_block"]
                assert "[INSPIRATION]" in ctx_block
                assert expected_phrase in ctx_block
                # G3 provider isolation & zero internal SB ID / score leak
                assert DeterministicContextRenderer.verify_provider_information_isolation(ctx_block)
                for forbidden_tok in ("N1", "SL_", "pir_", "conf=", "max_z=", "score="):
                    assert forbidden_tok not in ctx_block

            assert len(llm_calls) == 0
        finally:
            pool.close()


# ---------------------------------------------------------------------------
# Scenario 2: Dual-channel mutex (pre-turn piggyback skips RESERVED)
# ---------------------------------------------------------------------------


def test_e2e_scenario2_dual_channel_mutex_preturn_skips_reserved(tmp_path: Path) -> None:
    with _live_truespan_server(tmp_path) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue",
            material_id="insp_mutex_01",
            sb_text="order_router.py 静默吞异常导致连接池悬挂",
            content="order_router.py 与回执校验链路均存在静默吞异常风险，建议核查统一守卫。",
        )

        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="user",
            mr_mem_url=base_url,
            truespan_inspiration_enabled=True,
            persona_by_agent={
                "xiyue": _make_persona("xiyue_v0", curiosity=0.86, longing=0.20),
            },
        )
        try:
            client = TestClient(create_app(pool))
            t_day = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)
            tk = client.post(
                "/v1/ticks",
                json={"agent_id": "xiyue", "now": t_day.isoformat()},
            ).json()
            wake = tk["wake"]
            assert isinstance(wake, dict)
            rec = _get_material_row(ts_pool, "user:xiyue", "insp_mutex_01")
            assert rec is not None and rec.status == "RESERVED"

            # Concurrent Channel-1 pre_turn piggyback on exact matching query MUST return None
            code_s, body_s = _post_json(
                f"{base_url}/v1/memory/search",
                {
                    "user_id": "user:xiyue",
                    "session_id": "s_live",
                    "query": "order_router.py 静默吞异常怎么排查",
                    "include_proposal_context": True,
                    "include_inspiration_piggyback": True,
                },
            )
            assert code_s == 200
            assert body_s.get("inspiration_piggyback") is None
            assert "[INSPIRATION_CANDIDATE" not in str(body_s.get("body_piggyback_instruction", ""))

            # After release back to PENDING, Channel-1 sees it again
            code_rel, body_rel = _post_json(
                f"{base_url}/v1/memory/inspirations/release",
                {"user_id": "user:xiyue", "wake_id": wake["wake_id"]},
            )
            assert code_rel == 200 and body_rel["material_id"] == "insp_mutex_01"
            code_s2, body_s2 = _post_json(
                f"{base_url}/v1/memory/search",
                {
                    "user_id": "user:xiyue",
                    "session_id": "s_live",
                    "query": "order_router.py 静默吞异常导致连接池悬挂怎么查",
                    "include_proposal_context": True,
                    "include_inspiration_piggyback": True,
                },
            )
            assert code_s2 == 200
            piggy = body_s2.get("inspiration_piggyback")
            assert isinstance(piggy, dict) and piggy["material_id"] == "insp_mutex_01"
        finally:
            pool.close()


# ---------------------------------------------------------------------------
# Scenario 3: Guard REWRITE keeps lease; REJECT & ABORT release lease back to PENDING
# ---------------------------------------------------------------------------


def test_e2e_scenario3_guard_rewrite_keeps_lease_and_reject_or_abort_releases(
    tmp_path: Path,
) -> None:
    with _live_truespan_server(tmp_path) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue",
            material_id="insp_guard_01",
            content="状态机重入守卫与离线对账链路存在同类缺口，可顺带核查。",
        )

        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="user",
            mr_mem_url=base_url,
            truespan_inspiration_enabled=True,
            persona_by_agent={
                "xiyue": _make_persona("xiyue_v0", curiosity=0.86, longing=0.20),
            },
        )
        try:
            client = TestClient(create_app(pool))
            t0 = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)

            # Establish a prior sent expression so banned_openings triggers REWRITE
            b0 = client.post(
                "/v1/turns/begin",
                json={
                    "agent_id": "xiyue",
                    "message": "记录一下今天先观察状态机日志。",
                    "channel": "chat",
                    "session_id": "s_g",
                    "message_id": "m0",
                    "occurred_at": t0.isoformat(),
                },
            ).json()
            assert (
                client.post(
                    "/v1/turns/commit",
                    json={
                        "agent_id": "xiyue",
                        "interaction_id": b0["interaction_id"],
                        "raw_body_response": "收到，先继续观察日志。",
                    },
                ).json()["ok"]
                is True
            )

            # Wake 1 -> guard REWRITE keeps lease RESERVED
            t1 = t0 + timedelta(hours=4)
            tk1 = client.post(
                "/v1/ticks",
                json={"agent_id": "xiyue", "now": t1.isoformat()},
            ).json()
            w1 = tk1["wake"]
            assert isinstance(w1, dict)
            pb1 = client.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": w1})
            assert pb1.status_code == 200

            g_rw = client.post(
                "/v1/proactive/guard",
                json={
                    "agent_id": "xiyue",
                    "wake_id": w1["wake_id"],
                    "raw_body_response": "在干嘛呢",
                },
            ).json()
            assert g_rw["ok"] is False and g_rw["disposition"] == "rewrite"
            rec_rw = _get_material_row(ts_pool, "user:xiyue", "insp_guard_01")
            assert rec_rw is not None and rec_rw.status == "RESERVED"
            assert rec_rw.reserved_wake_id == w1["wake_id"]

            # Trigger guard REJECT (missing temporal fact) -> releases lease!
            slot = pool.get_slot("xiyue")
            strict_guard = DeterministicExpressionGuardChain(
                config=ExpressionGuardConfig(
                    prefix_length=8,
                    transport_markers=("【助手】",),
                    banned_openings=("在干嘛",),
                    temporal_rules=(
                        TemporalConflictRule(
                            rule_id="req_missing_fact",
                            incompatible_dayparts=("night",),
                            phrases=("早安",),
                            temporal_fact_key="time.nonexistent_required_fact",
                        ),
                    ),
                )
            )
            orig_guard = slot.orchestrator.expression_guard
            slot.orchestrator.expression_guard = strict_guard
            try:
                g_rej = client.post(
                    "/v1/proactive/guard",
                    json={
                        "agent_id": "xiyue",
                        "wake_id": w1["wake_id"],
                        "raw_body_response": "刚复盘完状态机重入逻辑，要不要顺手查一下？",
                    },
                ).json()
            finally:
                slot.orchestrator.expression_guard = orig_guard
            assert g_rej["ok"] is False and g_rej["disposition"] == "reject"
            rec_rej = _get_material_row(ts_pool, "user:xiyue", "insp_guard_01")
            assert rec_rej is not None and rec_rej.status == "PENDING"
            assert rec_rej.reserved_wake_id is None

            # Wake 2 re-reserves the exact same material, then ABORT releases it back to PENDING
            t2 = t1 + timedelta(hours=4)
            tk2 = client.post(
                "/v1/ticks",
                json={"agent_id": "xiyue", "now": t2.isoformat()},
            ).json()
            w2 = tk2["wake"]
            assert isinstance(w2, dict)
            rec_w2 = _get_material_row(ts_pool, "user:xiyue", "insp_guard_01")
            assert rec_w2 is not None and rec_w2.status == "RESERVED"
            assert rec_w2.reserved_wake_id == w2["wake_id"]

            pb2 = client.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": w2})
            assert pb2.status_code == 200
            ab = client.post(
                "/v1/proactive/abort",
                json={"agent_id": "xiyue", "wake_id": w2["wake_id"], "reason": "outbox_failed"},
            ).json()
            assert ab["ok"] is True
            rec_ab = _get_material_row(ts_pool, "user:xiyue", "insp_guard_01")
            assert rec_ab is not None and rec_ab.status == "PENDING"
            assert rec_ab.reserved_wake_id is None

            # Wake 3 can reserve it again cleanly
            t3 = t2 + timedelta(hours=4)
            tk3 = client.post(
                "/v1/ticks",
                json={"agent_id": "xiyue", "now": t3.isoformat()},
            ).json()
            w3 = tk3["wake"]
            assert isinstance(w3, dict)
            rec_w3 = _get_material_row(ts_pool, "user:xiyue", "insp_guard_01")
            assert rec_w3 is not None and rec_w3.status == "RESERVED"
            assert rec_w3.reserved_wake_id == w3["wake_id"]
        finally:
            pool.close()


# ---------------------------------------------------------------------------
# Scenario 4: Commit consumes lease & ZERO factual self-pollution
# ---------------------------------------------------------------------------


def test_e2e_scenario4_commit_consumes_and_zero_factual_pollution(tmp_path: Path) -> None:
    with _live_truespan_server(tmp_path) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue",
            material_id="insp_s4_01",
            content="归档压缩与回放验签存在相似边界条件，建议核查是否可复用同一守卫。",
        )
        spans_before, sbs_before = _table_counts(ts_pool, "user:xiyue")

        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="user",
            mr_mem_url=base_url,
            truespan_inspiration_enabled=True,
            persona_by_agent={
                "xiyue": _make_persona("xiyue_v0", curiosity=0.86, longing=0.20),
            },
        )
        try:
            client = TestClient(create_app(pool))
            t_wake = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)
            tk = client.post(
                "/v1/ticks",
                json={"agent_id": "xiyue", "now": t_wake.isoformat()},
            ).json()
            wake = tk["wake"]
            assert isinstance(wake, dict)

            pb = client.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wake})
            assert pb.status_code == 200
            pg = client.post(
                "/v1/proactive/guard",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wake["wake_id"],
                    "raw_body_response": (
                        "突然想到之前归档压缩和回放验签的边界很像，"
                        "要不一起核查下？"
                    ),
                },
            ).json()
            assert pg["ok"] is True and pg["disposition"] == "accept"

            pc = client.post(
                "/v1/proactive/commit",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wake["wake_id"],
                    "delivery_receipt_id": "wb-rcpt-s4-001",
                    "delivered_at": (t_wake + timedelta(seconds=10)).isoformat(),
                },
            ).json()
            assert pc["ok"] is True

            rec = _get_material_row(ts_pool, "user:xiyue", "insp_s4_01")
            assert rec is not None and rec.status == "CONSUMED" and rec.consumed_at is not None

            # ZERO factual self-pollution: spans & semantic_blocks row delta MUST == 0
            spans_after, sbs_after = _table_counts(ts_pool, "user:xiyue")
            assert spans_after - spans_before == 0
            assert sbs_after - sbs_before == 0

            # Receipt recorded inspiration_material_id in delivery.sqlite
            slot = pool.get_slot("xiyue")
            rcpt = slot.proactive_ledger.get_receipt(wake["wake_id"])
            assert rcpt is not None and rcpt["inspiration_material_id"] == "insp_s4_01"
        finally:
            pool.close()


# ---------------------------------------------------------------------------
# Scenario 5: Process restart stub recovery settles COMMIT & ABORT leases
# ---------------------------------------------------------------------------


def test_e2e_scenario5_restart_stub_recovery_commit_and_abort(tmp_path: Path) -> None:
    with _live_truespan_server(tmp_path) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue",
            material_id="insp_restart_commit",
            content="重启恢复提交测试灵感素材，核查事务一致性。",
            priority_score=0.95,
        )
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:kayla",
            material_id="insp_restart_abort",
            content="重启恢复中止测试灵感素材，核查租约释放。",
            priority_score=0.95,
        )

        storage_root = tmp_path / "mr_agents"
        personas = {
            "xiyue": _make_persona("xiyue_v0", curiosity=0.86, longing=0.20),
            "kayla": _make_persona("kayla_v0", curiosity=0.86, longing=0.20),
        }

        # Phase 1: Drive BOTH agents through tick -> begin -> guard ACCEPT (persists auth stubs)
        pool1 = MultiAgentRuntimePool(
            storage_root=storage_root,
            default_user_id="user",
            mr_mem_url=base_url,
            truespan_inspiration_enabled=True,
            persona_by_agent=personas,
        )
        t_wake = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)
        try:
            client1 = TestClient(create_app(pool1))
            tk_x = client1.post(
                "/v1/ticks", json={"agent_id": "xiyue", "now": t_wake.isoformat()}
            ).json()
            wx = tk_x["wake"]
            assert isinstance(wx, dict)
            pb_x = client1.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wx})
            assert pb_x.status_code == 200
            gx = client1.post(
                "/v1/proactive/guard",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wx["wake_id"],
                    "raw_body_response": "刚才想到那个事务一致性的边界，要不顺手核查一下？",
                },
            ).json()
            assert gx["ok"] is True

            tk_k = client1.post(
                "/v1/ticks", json={"agent_id": "kayla", "now": t_wake.isoformat()}
            ).json()
            wk = tk_k["wake"]
            assert isinstance(wk, dict)
            pb_k = client1.post("/v1/proactive/begin", json={"agent_id": "kayla", "wake": wk})
            assert pb_k.status_code == 200
            gk = client1.post(
                "/v1/proactive/guard",
                json={
                    "agent_id": "kayla",
                    "wake_id": wk["wake_id"],
                    "raw_body_response": "刚留意到一个租约边界问题，方便一起看下吗？",
                },
            ).json()
            assert gk["ok"] is True

            rec_x_p1 = _get_material_row(ts_pool, "user:xiyue", "insp_restart_commit")
            rec_k_p1 = _get_material_row(ts_pool, "user:kayla", "insp_restart_abort")
            assert rec_x_p1 is not None and rec_x_p1.status == "RESERVED"
            assert rec_k_p1 is not None and rec_k_p1.status == "RESERVED"
        finally:
            pool1.close()  # Simulate process crash / restart!

        # Phase 2: Fresh MultiAgentRuntimePool recovers stubs and settles MR-Mem leases!
        pool2 = MultiAgentRuntimePool(
            storage_root=storage_root,
            default_user_id="user",
            mr_mem_url=base_url,
            truespan_inspiration_enabled=True,
            persona_by_agent=personas,
        )
        try:
            client2 = TestClient(create_app(pool2))
            # 5a. Recovered COMMIT settles MR-Mem lease -> CONSUMED
            pc_x = client2.post(
                "/v1/proactive/commit",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wx["wake_id"],
                    "delivery_receipt_id": "wb-restart-commit-001",
                    "delivered_at": (t_wake + timedelta(seconds=20)).isoformat(),
                },
            ).json()
            assert pc_x["ok"] is True
            rec_x = _get_material_row(ts_pool, "user:xiyue", "insp_restart_commit")
            assert (
                rec_x is not None
                and rec_x.status == "CONSUMED"
                and rec_x.consumed_at is not None
            )

            # 5b. Recovered ABORT releases MR-Mem lease -> PENDING (zero zombie lock)
            pa_k = client2.post(
                "/v1/proactive/abort",
                json={
                    "agent_id": "kayla",
                    "wake_id": wk["wake_id"],
                    "reason": "channel_timeout_after_restart",
                },
            ).json()
            assert pa_k["ok"] is True
            rec_k = _get_material_row(ts_pool, "user:kayla", "insp_restart_abort")
            assert rec_k is not None and rec_k.status == "PENDING"
            assert rec_k.reserved_wake_id is None
        finally:
            pool2.close()


# ---------------------------------------------------------------------------
# Scenario 6: Cross-turn user rebuttal (CONSUMED -> DISMISSED -> 0 recurrence)
# ---------------------------------------------------------------------------


def test_e2e_scenario6_post_delivery_rebuttal_dismiss_and_zero_recurrence(tmp_path: Path) -> None:
    from mr_mem_aml.truespan.body_proposal import estimate_prompt_tokens
    from mr_mem_aml.truespan.stretch import (
        SQLiteStretchStore,
        Stretch,
        StretchLink,
        compute_pair_sha256,
    )

    with _live_truespan_server(
        tmp_path, sleep_llm_fn=_offline_test_sleep_llm
    ) as (base_url, ts_pool):
        # 1. Seed 2 cross-session canonical SBs + 2 stretches + 1 SURFACE2_ANALOGY link
        ts_pool.add(
            {
                "user_id": "user:xiyue",
                "session_id": "sess_trade",
                "request_id": "req-s6-1",
                "messages": [
                    {
                        "role": "user",
                        "content": "实盘网关静默丢单排查完毕，已补加独立回执对账守卫。",
                        "timestamp": "2026-08-01T10:00:00Z",
                    }
                ],
                "inline_proposal": {
                    "v": 1,
                    "items": [
                        {
                            "action": "new",
                            "anchors": ["user"],
                            "text": "实盘网关静默丢单排查完毕并补加独立回执对账守卫",
                        }
                    ],
                },
            }
        )
        ts_pool.add(
            {
                "user_id": "user:xiyue",
                "session_id": "sess_fitness",
                "request_id": "req-s6-2",
                "messages": [
                    {
                        "role": "user",
                        "content": "手环步数同步偶发丢失，准备补一个本地持久化回执校验。",
                        "timestamp": "2026-08-04T10:00:00Z",
                    }
                ],
                "inline_proposal": {
                    "v": 1,
                    "items": [
                        {
                            "action": "new",
                            "anchors": ["user"],
                            "text": "手环步数同步偶发丢失并准备补加本地持久化回执校验",
                        }
                    ],
                },
            }
        )
        with ts_pool.lease("user:xiyue") as svc:
            n1 = svc.runtime.store.blocks[0].global_id
            n2 = svc.runtime.store.blocks[1].global_id
            st_a = Stretch(
                stretch_id="ST_A",
                stretch_sha256="sha_st_a_001",
                head_sb_id=n1,
                tail_sb_id=n1,
                member_sb_ids=(n1,),
                session_ids=("sess_trade",),
                is_closed=True,
                is_process_bearing=True,
                stretch_summary="实盘网关静默丢单并补加独立回执对账守卫",
                arc_type="BUG_FIX_REGRESSION",
                operator_tags=("receipt_guard",),
                slot_expectation="每笔回执完整落库",
                slot_rupture="异步回调偶发静默丢单",
                slot_diagnosis="缺少独立持久化回执对账",
                slot_operator="引入独立回执对账守卫",
                occurred_start="2026-08-01T10:00:00Z",
                occurred_end="2026-08-01T10:00:00Z",
                known_at="2026-08-01T10:00:00Z",
            )
            st_b = Stretch(
                stretch_id="ST_B",
                stretch_sha256="sha_st_b_002",
                head_sb_id=n2,
                tail_sb_id=n2,
                member_sb_ids=(n2,),
                session_ids=("sess_fitness",),
                is_closed=True,
                is_process_bearing=True,
                stretch_summary="手环步数同步偶发丢失并准备补加回执校验",
                arc_type="DESIGN_TRADEOFF",
                operator_tags=("local_checksum",),
                slot_expectation="同步记录完整保留",
                slot_rupture="蓝牙步数同步跨日边界漏记",
                slot_diagnosis="缺少本地持久化校验摘要",
                slot_operator="补加本地持久化校验摘要",
                occurred_start="2026-08-04T10:00:00Z",
                occurred_end="2026-08-04T10:00:00Z",
                known_at="2026-08-04T10:00:00Z",
            )
            lk = StretchLink(
                link_id="SL_" + compute_pair_sha256(st_a.stretch_sha256, st_b.stretch_sha256)[:12],
                stretch_a_id="ST_A",
                stretch_b_id="ST_B",
                link_kind="SURFACE2_ANALOGY",
                confidence=0.92,
                slot_alignment={"rupture_cos": 0.88, "operator_cos": 0.90},
                rationale="两侧均面临异步同步漏记并采用独立持久化核验守卫",
                derived_known_at="2026-08-04T10:00:00Z",
            )
            st_repo = SQLiteStretchStore(svc.sqlite_path)
            st_repo.upsert_stretches([st_a, st_b])
            st_repo.upsert_stretch_links([lk])

        # 2. Discover real inspiration via /v1/memory/sleep(discover_inspirations=True)
        code_sl0, body_sl0 = _post_json(
            f"{base_url}/v1/memory/sleep",
            {
                "user_id": "user:xiyue",
                "discover_inspirations": True,
                "inspiration_mode": "dream",
            },
        )
        assert code_sl0 == 200
        assert body_sl0["inspiration_report"]["discovered_materials"] == 1
        with ts_pool.lease("user:xiyue") as svc:
            pending_list = svc.get_inspiration_store().list_materials(statuses=("PENDING",))
            assert len(pending_list) >= 1
            insp_rec = pending_list[0]
            insp_id = insp_rec.material_id
            insp_pair_sig = insp_rec.pair_sig
            orig_sb_snapshot = [
                (b.global_id, b.lifecycle, b.text) for b in svc.runtime.store.blocks
            ]

        # 3. Proactive wakeup delivers & consumes insp_id
        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="user",
            mr_mem_url=base_url,
            truespan_inspiration_enabled=True,
            persona_by_agent={
                "xiyue": _make_persona("xiyue_v0", curiosity=0.86, longing=0.20),
            },
        )
        try:
            client = TestClient(create_app(pool))
            t_wake = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)
            tk = client.post(
                "/v1/ticks", json={"agent_id": "xiyue", "now": t_wake.isoformat()}
            ).json()
            wake = tk["wake"]
            assert isinstance(wake, dict)
            pb_s6 = client.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wake})
            assert pb_s6.status_code == 200
            g_ok = client.post(
                "/v1/proactive/guard",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wake["wake_id"],
                    "raw_body_response": (
                        "刚想到实盘网关和手环步数同步都碰到回执漏记，"
                        "要不要共用守卫？"
                    ),
                },
            ).json()
            assert g_ok["ok"] is True
            c_ok = client.post(
                "/v1/proactive/commit",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wake["wake_id"],
                    "delivery_receipt_id": "wb-s6-001",
                    "delivered_at": (t_wake + timedelta(seconds=15)).isoformat(),
                },
            ).json()
            assert c_ok["ok"] is True
            assert _get_material_row(ts_pool, "user:xiyue", insp_id).status == "CONSUMED"

            # 4. Next user turn rejects the link -> /v1/turns/begin injects <= 35-tok hint
            t_reply = t_wake + timedelta(minutes=20)
            b_rep = client.post(
                "/v1/turns/begin",
                json={
                    "agent_id": "xiyue",
                    "message": "这两件事根本不是一码事，实盘网关和手环步数完全独立别混谈。",
                    "channel": "chat",
                    "session_id": "sess_rebut",
                    "message_id": "m_rebut_1",
                    "occurred_at": t_reply.isoformat(),
                },
            )
            assert b_rep.status_code == 200
            b_json = b_rep.json()
            assert b_json["pending_proactive_inspiration_id"] == insp_id
            prop_inst = str(b_json["truespan_proposal_instruction"])
            hint_line = prop_inst.splitlines()[-1]
            assert "dismissed_inspiration_ids" in hint_line and insp_id in hint_line
            assert estimate_prompt_tokens(hint_line) <= 35

            # 5. Body emits <mr_mem_proposal> with dismissed_inspiration_ids -> /v1/turns/commit
            proposal_payload = json.dumps(
                {
                    "v": 1,
                    "items": [
                        {
                            "action": "new",
                            "anchors": ["user"],
                            "text": "用户明确区分实盘网关与手环步数同步为独立事务",
                        }
                    ],
                    "dismissed_inspiration_ids": [insp_id],
                },
                ensure_ascii=False,
            )
            raw_reply = (
                "明白了，这两边完全分开处理，后面不会再把它们关联在一起。\n"
                f"<mr_mem_proposal>{proposal_payload}</mr_mem_proposal>"
            )
            c_rep = client.post(
                "/v1/turns/commit",
                json={
                    "agent_id": "xiyue",
                    "interaction_id": b_json["interaction_id"],
                    "raw_body_response": raw_reply,
                },
            )
            assert c_rep.status_code == 200
            c_json = c_rep.json()
            assert c_json["ok"] is True
            assert "<mr_mem_proposal>" not in c_json["prose"]
            assert c_json["memory_sync_status"] == "synced"

            # Pending proactive inspiration marker auto-cleared on user turn commit
            slot = pool.get_slot("xiyue")
            assert (
                slot.proactive_ledger.get_pending_proactive_inspiration(
                    agent_id="xiyue", now=t_reply + timedelta(minutes=1)
                )
                is None
            )

            # Assert CONSUMED -> DISMISSED & pair_sig written into rejected_inspirations
            rec_dis = _get_material_row(ts_pool, "user:xiyue", insp_id)
            assert rec_dis is not None and rec_dis.status == "DISMISSED"
            assert rec_dis.reserved_wake_id is None
            with ts_pool.lease("user:xiyue") as svc:
                assert insp_pair_sig in svc.get_inspiration_store().load_rejected_sigs()

            # 6. Re-run /v1/memory/sleep(discover_inspirations=True) -> 0 recurrence & SBs intact!
            code_sl1, body_sl1 = _post_json(
                f"{base_url}/v1/memory/sleep",
                {
                    "user_id": "user:xiyue",
                    "discover_inspirations": True,
                    "inspiration_mode": "dream",
                },
            )
            assert code_sl1 == 200
            assert body_sl1["inspiration_report"]["new_active_sbs"] >= 1
            assert body_sl1["inspiration_report"]["discovered_materials"] == 0
            assert body_sl1["inspiration_report"]["pending_materials"] == 0

            with ts_pool.lease("user:xiyue") as svc:
                cur_by_id = {
                    b.global_id: (b.lifecycle, b.text) for b in svc.runtime.store.blocks
                }
                for gid, life, txt in orig_sb_snapshot:
                    assert cur_by_id[gid] == (life, txt)
        finally:
            pool.close()


# ---------------------------------------------------------------------------
# Scenario 7: Multi-agent tenant isolation (xiyue vs kayla) & abstract_only 403
# ---------------------------------------------------------------------------


def test_e2e_scenario7_multi_agent_tenant_isolation_and_abstract_only_403(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scoped_tokens = {
        "tok-agent-full-01": {
            "principal_id": "mr_agents_full",
            "user_ids": ["*"],
            "allowed_scopes": ["*"],
            "capabilities": ["memory.read", "memory.write", "memory.sleep"],
            "read_tier": "full",
        },
        "tok-public-abs-01": {
            "principal_id": "public_gateway",
            "user_ids": ["*"],
            "allowed_scopes": ["*"],
            "capabilities": ["memory.read", "memory.write"],
            "read_tier": "abstract_only",
        },
    }
    monkeypatch.setenv("TEST_MR_FULL_TOKEN", "tok-agent-full-01")

    with _live_truespan_server(tmp_path, scoped_tokens=scoped_tokens) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue",
            material_id="insp_x_only",
            content="仅属于西月的网关回执线索核查建议。",
        )
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:kayla",
            material_id="insp_k_only",
            content="仅属于凯拉的离线索引重构线索核查建议。",
        )

        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="user",
            mr_mem_url=base_url,
            mr_mem_token_env="TEST_MR_FULL_TOKEN",
            truespan_inspiration_enabled=True,
            persona_by_agent={
                "xiyue": _make_persona("xiyue_v0", curiosity=0.86, longing=0.20),
                "kayla": _make_persona("kayla_v0", curiosity=0.86, longing=0.20),
            },
        )
        try:
            client = TestClient(create_app(pool))
            t_day = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)

            tk_x = client.post(
                "/v1/ticks", json={"agent_id": "xiyue", "now": t_day.isoformat()}
            ).json()
            tk_k = client.post(
                "/v1/ticks", json={"agent_id": "kayla", "now": t_day.isoformat()}
            ).json()
            assert isinstance(tk_x["wake"], dict) and isinstance(tk_k["wake"], dict)

            pb_x = client.post(
                "/v1/proactive/begin", json={"agent_id": "xiyue", "wake": tk_x["wake"]}
            ).json()
            pb_k = client.post(
                "/v1/proactive/begin", json={"agent_id": "kayla", "wake": tk_k["wake"]}
            ).json()

            assert "仅属于西月的网关回执线索" in pb_x["turn_context_block"]
            assert "仅属于凯拉的离线索引重构线索" not in pb_x["turn_context_block"]

            assert "仅属于凯拉的离线索引重构线索" in pb_k["turn_context_block"]
            assert "仅属于西月的网关回执线索" not in pb_k["turn_context_block"]

            # Public-domain abstract_only scoped token -> HTTP 403 + AuditLedger zero-plaintext
            code_403, _ = _post_json(
                f"{base_url}/v1/memory/inspirations/reserve",
                {"user_id": "user:xiyue", "wake_id": "wake-public-blocked"},
                bearer="tok-public-abs-01",
            )
            assert code_403 == 403
            ok_chain, count, err = ts_pool.audit.verify_chain()
            assert ok_chain is True and err is None and count >= 3
        finally:
            pool.close()


# ---------------------------------------------------------------------------
# Scenario 8: Fail-Soft when MR-Mem unreachable + throttled_daydream + 0 lce-core dep
# ---------------------------------------------------------------------------


def test_e2e_scenario8_fail_soft_and_throttled_daydream_and_zero_lce(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify zero lce-core hard dependency even when `lce` is explicitly blocked
    monkeypatch.setitem(sys.modules, "lce", None)

    # Grab an unused loopback port so connections immediately fail
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    unreachable_url = f"http://127.0.0.1:{closed_port}"

    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "mr_agents",
        default_user_id="user",
        mr_mem_url=unreachable_url,
        truespan_inspiration_enabled=True,
        persona_by_agent={
            "xiyue": _make_persona("xiyue_v0", curiosity=0.86, longing=0.20),
        },
    )
    try:
        client = TestClient(create_app(pool))
        t_day = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)
        # /v1/ticks succeeds cleanly even with MR-Mem unreachable (inspiration_material=None)
        tk = client.post(
            "/v1/ticks", json={"agent_id": "xiyue", "now": t_day.isoformat()}
        )
        assert tk.status_code == 200
        wake = tk.json()["wake"]
        assert isinstance(wake, dict)

        pb = client.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wake})
        assert pb.status_code == 200
        assert "[INSPIRATION]" not in pb.json()["turn_context_block"]

        pg = client.post(
            "/v1/proactive/guard",
            json={
                "agent_id": "xiyue",
                "wake_id": wake["wake_id"],
                "raw_body_response": "刚整理完今天的事情，想问问你那边进展顺利吗？",
            },
        )
        assert pg.status_code == 200 and pg.json()["ok"] is True

        pc = client.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": wake["wake_id"],
                "delivery_receipt_id": "wb-failsoft-001",
                "delivered_at": (t_day + timedelta(seconds=5)).isoformat(),
            },
        )
        assert pc.status_code == 200 and pc.json()["ok"] is True
    finally:
        pool.close()

    # Dual-rate refresh test: queue_only (0 calls) vs throttled_daydream (cooldown >= 60m)
    with _live_truespan_server(
        tmp_path, sleep_llm_fn=_offline_test_sleep_llm
    ) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue",
            material_id="insp_throttle_01",
            content="节流刷新校验素材内容。",
        )
        http_client = MrMemClient(base_url=base_url, user_id="user:xiyue", timeout=5.0)
        q_worker = TrueSpanInspirationBackgroundWorker.from_http(
            http_client, tick_refresh_mode="queue_only"
        )
        t_ref = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)
        r_q = q_worker.refresh(mode=CognitiveMode.DAYDREAM, now=t_ref)
        assert r_q.refreshed is False and r_q.skipped_reason == "queue_only"

        td_worker = TrueSpanInspirationBackgroundWorker.from_http(
            http_client,
            tick_refresh_mode="throttled_daydream",
            daydream_cooldown_minutes=60,
        )
        r1 = td_worker.refresh(mode=CognitiveMode.DAYDREAM, now=t_ref)
        assert r1.refreshed is True and r1.new_active_sbs == 1
        r2 = td_worker.refresh(mode=CognitiveMode.DAYDREAM, now=t_ref + timedelta(minutes=30))
        assert r2.refreshed is False and r2.skipped_reason == "cooldown"
        r3 = td_worker.refresh(mode=CognitiveMode.DAYDREAM, now=t_ref + timedelta(minutes=61))
        assert r3.refreshed is True and r3.new_active_sbs == 0

    # Unreachable throttled_daydream fail-softs cleanly
    dead_client = MrMemClient(base_url=unreachable_url, user_id="user:xiyue", timeout=1.0)
    dead_worker = TrueSpanInspirationBackgroundWorker.from_http(
        dead_client, tick_refresh_mode="throttled_daydream"
    )
    r_err = dead_worker.refresh(mode=CognitiveMode.DAYDREAM, now=t_ref)
    assert r_err.refreshed is False and str(r_err.skipped_reason).startswith("error:")
    assert dead_worker.reserve_next("wake-dead") is None


def test_default_disabled_and_in_process_truespan_inspiration_port(tmp_path: Path) -> None:
    """Default pool keeps TrueSpan inspiration OFF; in_process mode works via narrow port."""
    from mr_mem_aml.truespan.inspiration_trigger import (
        TRIGGER_CROSS_DOMAIN,
        InspirationRecord,
        compute_pairwise_root_signature,
        sanitize_inspiration_content,
    )

    pool_off = MultiAgentRuntimePool(
        storage_root=tmp_path / "off_agents",
        default_user_id="user",
        mr_mem_in_process=False,
    )
    try:
        slot_off = pool_off.get_slot("xiyue")
        assert slot_off.truespan_inspiration_worker is None
        assert slot_off.ticker._inspiration_queue is None
    finally:
        pool_off.close()

    pool_ip = MultiAgentRuntimePool(
        storage_root=tmp_path / "ip_agents",
        default_user_id="user",
        mr_mem_in_process=True,
        truespan_inspiration_enabled=True,
        persona_by_agent={"xiyue": _make_persona("xiyue_v0", curiosity=0.86, longing=0.20)},
    )
    try:
        slot_ip = pool_ip.get_slot("xiyue")
        assert slot_ip.truespan_inspiration_worker is not None
        assert slot_ip.truespan_inline_engine is not None
        svc = slot_ip.truespan_inline_engine._service
        assert svc is not None
        svc.add(
            {
                "user_id": "user:xiyue",
                "session_id": "s_ip",
                "request_id": "req-ip-1",
                "messages": [
                    {
                        "role": "user",
                        "content": "确认进程内 TrueSpan 灵感窄契约绑定。",
                        "timestamp": "2026-08-01T10:00:00Z",
                    }
                ],
                "inline_proposal": {
                    "v": 1,
                    "items": [
                        {
                            "action": "new",
                            "anchors": ["user"],
                            "text": "确认进程内 TrueSpan 灵感窄契约绑定并完成校验",
                        }
                    ],
                },
            }
        )
        svc.get_inspiration_store().insert_material(
            InspirationRecord(
                material_id="insp_ip_01",
                pair_sig=compute_pairwise_root_signature(TRIGGER_CROSS_DOMAIN, "N1", "N1"),
                trigger_kind=TRIGGER_CROSS_DOMAIN,
                content=sanitize_inspiration_content("进程内测试灵感素材，核查守卫一致性。"),
                support_sb_ids=("N1",),
                created_at="2026-08-02T00:00:00Z",
                expires_at="2099-12-31T23:59:59Z",
                status="PENDING",
                priority_score=0.90,
            )
        )
        mat = slot_ip.truespan_inspiration_worker.reserve_next("wake-ip-1")
        assert mat is not None and mat.material_id == "insp_ip_01"
        assert slot_ip.truespan_inspiration_worker.consume_for_wake("wake-ip-1") == "insp_ip_01"
    finally:
        pool_ip.close()

