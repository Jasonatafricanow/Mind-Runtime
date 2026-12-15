"""Dual-repo regression tests for v0.3.3 / MR-Mem v0.4.3 inspiration delivery H1 race interlock."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.host.test_truespan_proactive_inspiration_e2e import (
    _get_material_row,
    _live_truespan_server,
    _make_persona,
    _seed_sb_and_inspiration,
)

from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app
from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.integrations.truespan_inline_adapter import TrueSpanInlineMemoryEngine
from mind_runtime.integrations.truespan_inspiration import TrueSpanInspirationBackgroundWorker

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


def test_proactive_guard_aborts_outbound_delivery_on_concurrent_forgets_race(
    tmp_path: Path,
) -> None:
    """reserve_next -> concurrent forgets -> /v1/proactive/guard rejects outbound send (0 leak)."""
    with _live_truespan_server(tmp_path) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue",
            material_id="insp_race_forgets_e2e",
            content="归档压缩与回放验签存在相似边界条件，建议核查是否可复用同一守卫。",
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
            t_wake = datetime(2026, 12, 9, 4, 0, tzinfo=UTC)
            tk = client.post(
                "/v1/ticks",
                json={"agent_id": "xiyue", "now": t_wake.isoformat()},
            ).json()
            wake = tk["wake"]
            assert isinstance(wake, dict)
            rec_res = _get_material_row(ts_pool, "user:xiyue", "insp_race_forgets_e2e")
            assert rec_res is not None and rec_res.status == "RESERVED"

            pb = client.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wake})
            assert pb.status_code == 200

            # Concurrent forgets seals supporting block N1 before guard authorizes outbound send
            ts_pool.add(
                {
                    "user_id": "user:xiyue",
                    "request_id": "race-forgets-n1",
                    "session_id": "sess_forget_race",
                    "messages": [
                        {
                            "role": "user",
                            "speaker": "User",
                            "timestamp": "2026-12-09T04:01:00Z",
                            "content": "请彻底遗忘关于归档压缩和回放验签那段旧记录。",
                        }
                    ],
                    "inline_proposal": {
                        "v": 1,
                        "items": [
                            {
                                "action": "forgets",
                                "anchors": ["user"],
                                "forgets": ["N1"],
                                "text": "用户要求遗忘归档压缩与回放验签旧记录",
                            }
                        ],
                    },
                }
            )

            pg = client.post(
                "/v1/proactive/guard",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wake["wake_id"],
                    "raw_body_response": "刚想到归档压缩和回放验签的边界很像，要不一起核查下？",
                },
            ).json()
            assert pg["ok"] is False
            assert pg["disposition"] == "reject"
            assert pg.get("would_send") is None
            assert "inspiration_invalidated_by_support" in (pg.get("reason_codes") or [])

            rec_after = _get_material_row(ts_pool, "user:xiyue", "insp_race_forgets_e2e")
            assert rec_after is not None and rec_after.status == "INVALIDATED_BY_SUPPORT"
        finally:
            pool.close()


def test_consume_for_wake_rejects_concurrent_updates_and_preturn_drops_stale_piggyback(
    tmp_path: Path,
) -> None:
    """Concurrent updates invalidates RESERVED consume and blocks pre_turn piggyback injection."""
    with _live_truespan_server(tmp_path) as (base_url, ts_pool):
        _seed_sb_and_inspiration(
            ts_pool,
            user_id="user:xiyue",
            material_id="insp_race_updates_e2e",
            content="归档压缩与回放验签存在相似边界条件，建议核查是否可复用同一守卫。",
        )
        mr_client = MrMemClient(
            base_url,
            user_id="user:xiyue",
            api_mode="truespan_v41",
            compile_profile="work",
        )
        worker = TrueSpanInspirationBackgroundWorker.from_http(mr_client)
        mat = worker.reserve_next("wake-updates-e2e")
        assert mat is not None and mat.material_id == "insp_race_updates_e2e"

        # Concurrent updates supersedes N1 before consume
        ts_pool.add(
            {
                "user_id": "user:xiyue",
                "request_id": "race-updates-n1",
                "session_id": "sess_update_race",
                "messages": [
                    {
                        "role": "user",
                        "speaker": "User",
                        "timestamp": "2026-12-09T04:05:00Z",
                        "content": "归档压缩已改为独立流式校验方案，原边界守卫需求已废止。",
                    }
                ],
                "inline_proposal": {
                    "v": 1,
                    "items": [
                        {
                            "action": "updates",
                            "anchors": ["user"],
                            "updates": ["N1"],
                            "text": "归档压缩改用独立流式校验方案并取代旧边界守卫方案",
                        }
                    ],
                },
            }
        )

        detail = worker.consume_for_wake_detail("wake-updates-e2e")
        assert detail["consumed"] is False
        assert detail["invalidated_by_support"] is True
        assert detail["material_id"] is None
        assert worker.consume_for_wake("wake-updates-e2e") is None

        rec_after = _get_material_row(ts_pool, "user:xiyue", "insp_race_updates_e2e")
        assert rec_after is not None and rec_after.status == "INVALIDATED_BY_SUPPORT"

        # Pre-turn piggyback must return None and never inject invalidated candidate
        engine = TrueSpanInlineMemoryEngine.from_http(mr_client, compile_profile="work")
        turn_ctx = engine.pre_turn(
            session_id="sess_preturn",
            user_message="归档压缩和回放验签边界怎么处理",
            include_inspiration_piggyback=True,
        )
        assert turn_ctx.inspiration_piggyback is None
        assert "[INSPIRATION_CANDIDATE" not in turn_ctx.body_piggyback_instruction
