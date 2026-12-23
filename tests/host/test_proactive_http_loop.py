"""End-to-end HTTP tests for proactive ticks, wake lifecycle, and anti-spam gates."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app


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


def _wrap(prose: str, units: list[dict[str, object]]) -> str:
    body = json.dumps({"schema_version": "semantic_ir_v1", "units": units}, ensure_ascii=False)
    return f"{prose}\n<mr_ir>{body}</mr_ir>"


def _receipts(db: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(str(db)) as conn:
        q = "SELECT wake_id, delivery_receipt_id, prose FROM proactive_receipts"
        return [(str(r[0]), str(r[1]), str(r[2])) for r in conn.execute(q).fetchall()]


def _mr_mem_count(aml_dir: Path) -> int | None:
    if not aml_dir.is_dir():
        return None
    total = 0
    found = False
    for db in aml_dir.rglob("aml_source.sqlite"):
        found = True
        with sqlite3.connect(str(db)) as conn:
            row = conn.execute("SELECT COUNT(1) FROM messages").fetchone()
            total += int(row[0]) if row else 0
    return total if found else None


def test_proactive_http_full_loop_and_anti_spam_gates(tmp_path: Path) -> None:
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="user")
    try:
        client = TestClient(create_app(pool))

        def tick(at: datetime) -> dict[str, object]:
            r = client.post("/v1/ticks", json={"agent_id": "xiyue", "now": at.isoformat()})
            return dict(r.json())

        t0 = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)  # 10:00 Asia/Shanghai
        # 1. Warm + question inbound turn
        b1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "刚跟你聊完开心多了，对了你周末想去爬山吗？",
                "channel": "chat",
                "session_id": "s-pro",
                "message_id": "m-1",
                "occurred_at": t0.isoformat(),
            },
        )
        assert b1.status_code == 200
        rel = {"polarity": "warm", "intensity": "high", "facet": "closeness"}
        units: list[dict[str, object]] = [
            {
                "quote": "刚跟你聊完开心多了",
                "kind": "interpersonal",
                "status": "settled",
                "durable": False,
                "summary": "用户表示聊天后心情变好",
                "relational_signal": rel,
            },
            {
                "quote": "你周末想去爬山吗",
                "kind": "question",
                "status": "settled",
                "durable": True,
                "summary": "用户询问周末是否想去爬山",
            },
        ]
        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1.json()["interaction_id"],
                "raw_body_response": _wrap("周末如果天气好可以一起去呀。", units),
            },
        )
        assert c1.status_code == 200 and c1.json()["ok"] is True
        mem_dir = tmp_path / "agents" / "xiyue" / "mr_mem_aml"
        mem_before = _mr_mem_count(mem_dir)

        # 2. +5m (10:05 local): active_conversation gate defers tick
        tk_a = tick(t0 + timedelta(minutes=5))
        assert tk_a["wake"] is None and "active_conversation" in str(tk_a["deferred_reasons"])

        # 3. +24h (next day 10:00 local, calibrated for 24h longing half-life) -> WakeSignal
        t_wake = t0 + timedelta(hours=24)
        tk_ok = tick(t_wake)
        wake = tk_ok["wake"]
        assert tk_ok["allowed"] == 1 and isinstance(wake, dict)
        wid = str(wake["wake_id"])
        assert tk_ok["workbench_dedupe_key"] == f"mr-proactive:xiyue:{wid}"

        # 4. /v1/proactive/begin -> dynamic turn_context_block (no <mr_ir> prompt)
        pb = client.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wake})
        assert pb.status_code == 200
        blk = pb.json()["turn_context_block"]
        assert blk and "<mr_ir>" not in blk

        # 5. /v1/proactive/guard blocks cliche opening, then accepts natural message
        g_bad = client.post(
            "/v1/proactive/guard",
            json={"agent_id": "xiyue", "wake_id": wid, "raw_body_response": "在干嘛呢"},
        ).json()
        assert g_bad["ok"] is False and g_bad["disposition"] == "rewrite"
        raw_ok = "刚看到晚霞很好看，突然想到你说的周末爬山。\n<mr_ir>{}</mr_ir>"
        g_ok = client.post(
            "/v1/proactive/guard",
            json={"agent_id": "xiyue", "wake_id": wid, "raw_body_response": raw_ok},
        ).json()
        assert g_ok["ok"] is True and "<mr_ir>" not in g_ok["clean_prose"]

        # 6. Blank receipt rejected (400); real receipt persisted to delivery.sqlite
        bad = client.post(
            "/v1/proactive/commit",
            json={"agent_id": "xiyue", "wake_id": wid, "delivery_receipt_id": "  "},
        )
        assert bad.status_code == 400
        ok_c = client.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": wid,
                "delivery_receipt_id": "wb-outbox-001",
                "delivered_at": (t_wake + timedelta(seconds=5)).isoformat(),
            },
        )
        assert ok_c.status_code == 200 and ok_c.json()["ok"] is True
        delivery_db = tmp_path / "agents" / "xiyue" / "delivery.sqlite"
        assert len(_receipts(delivery_db)) == 1 and _receipts(delivery_db)[0][1] == "wb-outbox-001"
        assert _mr_mem_count(mem_dir) == mem_before

        # 7-8. Quiet hours (02:30 local) & next daytime (unanswered proactive) both defer
        tk_q = tick(datetime(2026, 12, 9, 18, 30, tzinfo=UTC))
        assert tk_q["wake"] is None and "quiet_hours" in str(tk_q["deferred_reasons"])
        t_next = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
        tk_w = tick(t_next)
        assert tk_w["wake"] is None and "awaiting_user_reply" in str(tk_w["deferred_reasons"])

        # 9. User replies -> unlocks counter; +24h later proactive wake succeeds again
        b2 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "昨天睡得早没看到，周末爬山算我一个！",
                "channel": "chat",
                "session_id": "s-pro",
                "message_id": "m-2",
                "occurred_at": (t_next + timedelta(minutes=5)).isoformat(),
            },
        ).json()
        c2_body = {
            "agent_id": "xiyue",
            "interaction_id": b2["interaction_id"],
            "raw_body_response": "太好了！",
        }
        assert client.post("/v1/turns/commit", json=c2_body).json()["ok"] is True
        tk2 = tick(t_next + timedelta(hours=24))
        w2 = tk2["wake"]
        assert tk2["allowed"] == 1 and isinstance(w2, dict)

        # Abort does not write to proactive_receipts; OW shim rewrites dynamic links
        pb2 = client.post("/v1/proactive/begin", json={"agent_id": "xiyue", "wake": w2})
        assert pb2.status_code == 200
        ab = client.post(
            "/v1/proactive/abort",
            json={"agent_id": "xiyue", "wake_id": w2["wake_id"], "reason": "channel_down"},
        ).json()
        assert ab["ok"] is True and len(_receipts(delivery_db)) == 1
        ow_html = client.get("/ow/xiyue/").text
        assert "OWRuntimeScope.withRuntime" in ow_html and "/debug/" in ow_html
    finally:
        pool.close()


def test_pre_begin_abort_and_stale_allowed_reclaim_prevent_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-begin /v1/proactive/abort and stale ALLOWED reclamation prevent permanent deadlock."""
    monkeypatch.setenv("MR_PROACTIVE_COOLDOWN_MINUTES", "30")
    monkeypatch.setenv("MR_PROACTIVE_QUIET_HOURS", "off")
    monkeypatch.setenv("MR_PROACTIVE_MAX_UNANSWERED", "2")
    monkeypatch.setenv("MR_PROACTIVE_MAX_PER_DAY", "off")
    monkeypatch.setenv("MR_PROACTIVE_STALE_ALLOWED_MINUTES", "10")

    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="user")
    try:
        client = TestClient(create_app(pool))

        # 0. Seed initial affect timestamp, then advance +24h to 02:30 BJT (quiet hours off)
        t0 = datetime(2026, 12, 7, 18, 30, tzinfo=UTC)
        client.post("/v1/ticks", json={"agent_id": "xiyue", "now": t0.isoformat()})

        # 1. Tick at 02:30 BJT (quiet hours disabled via env) -> wake fires immediately
        t1 = t0 + timedelta(hours=24)  # 2026-12-08 18:30 UTC = 02:30 Asia/Shanghai
        tk1 = client.post("/v1/ticks", json={"agent_id": "xiyue", "now": t1.isoformat()}).json()
        w1 = tk1["wake"]
        assert tk1["allowed"] == 1 and isinstance(w1, dict)

        # 2. Pre-begin abort (e.g. host_busy before /v1/proactive/begin) must settle ALLOWED
        ab1 = client.post(
            "/v1/proactive/abort",
            json={"agent_id": "xiyue", "wake_id": w1["wake_id"], "reason": "host_busy"},
        ).json()
        assert ab1["ok"] is True and ab1["status"] == "aborted"

        # Idempotent replay of pre-begin abort returns already_processed
        ab1_dup = client.post(
            "/v1/proactive/abort",
            json={"agent_id": "xiyue", "wake_id": w1["wake_id"], "reason": "host_busy"},
        ).json()
        assert ab1_dup["ok"] is True and ab1_dup["status"] == "already_processed"

        # 3. Next tick (+15m) is NOT deadlocked and emits a new wake; abandon it without abort
        t2 = t1 + timedelta(minutes=15)
        tk2 = client.post("/v1/ticks", json={"agent_id": "xiyue", "now": t2.isoformat()}).json()
        w2 = tk2["wake"]
        assert tk2["allowed"] == 1 and isinstance(w2, dict) and w2["wake_id"] != w1["wake_id"]

        # 4. Tick after stale_allowed_ttl (+15m > 10m) reclaims abandoned ALLOWED & fires again
        t3 = t2 + timedelta(minutes=15)
        tk3 = client.post("/v1/ticks", json={"agent_id": "xiyue", "now": t3.isoformat()}).json()
        w3 = tk3["wake"]
        assert tk3["allowed"] == 1 and isinstance(w3, dict) and w3["wake_id"] != w2["wake_id"]

        # 5. Deliver 2 unanswered proactive messages 30m apart (env cooldown=30, max_unanswered=2)
        for idx, (tw, wk) in enumerate(((t3, w3),), start=1):
            assert client.post(
                "/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wk}
            ).status_code == 200
            assert client.post(
                "/v1/proactive/guard",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wk["wake_id"],
                    "raw_body_response": f"窗外路灯还亮着，想起你说过的话 #{idx}。",
                },
            ).json()["ok"] is True
            assert client.post(
                "/v1/proactive/commit",
                json={
                    "agent_id": "xiyue",
                    "wake_id": wk["wake_id"],
                    "delivery_receipt_id": f"tg:r-{idx}",
                    "delivered_at": (tw + timedelta(seconds=5)).isoformat(),
                },
            ).json()["ok"] is True

        # +15m (< 30m cooldown) -> deferred by proactive_cooldown
        tk_cd = client.post(
            "/v1/ticks", json={"agent_id": "xiyue", "now": (t3 + timedelta(minutes=15)).isoformat()}
        ).json()
        assert tk_cd["wake"] is None and "proactive_cooldown" in str(tk_cd["deferred_reasons"])

        # +31m (>= 30m cooldown, unanswered=1 < 2) -> 2nd proactive message allowed!
        t4 = t3 + timedelta(minutes=31)
        tk4 = client.post("/v1/ticks", json={"agent_id": "xiyue", "now": t4.isoformat()}).json()
        w4 = tk4["wake"]
        assert tk4["allowed"] == 1 and isinstance(w4, dict)
        assert client.post(
            "/v1/proactive/begin", json={"agent_id": "xiyue", "wake": w4}
        ).status_code == 200
        assert client.post(
            "/v1/proactive/guard",
            json={
                "agent_id": "xiyue",
                "wake_id": w4["wake_id"],
                "raw_body_response": "刚翻到一张旧照片，留着等你醒了再慢慢聊。",
            },
        ).json()["ok"] is True
        assert client.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": w4["wake_id"],
                "delivery_receipt_id": "tg:r-2",
                "delivered_at": (t4 + timedelta(seconds=5)).isoformat(),
            },
        ).json()["ok"] is True

        # +31m again (unanswered=2 >= 2) -> deferred by awaiting_user_reply
        t5 = t4 + timedelta(minutes=31)
        tk5 = client.post("/v1/ticks", json={"agent_id": "xiyue", "now": t5.isoformat()}).json()
        assert tk5["wake"] is None and "awaiting_user_reply" in str(tk5["deferred_reasons"])
    finally:
        pool.close()


def test_cooling_off_does_not_leak_allowed_intent(tmp_path: Path) -> None:
    """Suppressing a wake on cooling_off settles ALLOWED so later ticks recover."""
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="user")
    try:
        client = TestClient(create_app(pool))
        t0 = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)
        b1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "你根本没听我说话，太敷衍了！",
                "channel": "chat",
                "session_id": "s-cool",
                "message_id": "m-cool-1",
                "occurred_at": t0.isoformat(),
            },
        ).json()
        angry_ir = _wrap(
            "好，我先冷静一下。",
            [
                {
                    "quote": "你根本没听我说话",
                    "kind": "interpersonal",
                    "status": "settled",
                    "durable": False,
                    "summary": "用户严厉指责敷衍",
                    "relational_signal": {
                        "polarity": "harsh",
                        "intensity": "high",
                        "facet": "conflict",
                    },
                }
            ],
        )
        assert client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": angry_ir,
            },
        ).json()["ok"] is True

        # Trigger cooling_off tick
        t1 = t0 + timedelta(minutes=20)
        tk1 = client.post("/v1/ticks", json={"agent_id": "xiyue", "now": t1.isoformat()}).json()
        assert tk1["wake"] is None
        slot = pool.get_slot("xiyue")
        allowed_proactive = slot.run(
            lambda: [
                i
                for i in slot.intent_lifecycle.backend.current(slot.user_scope)
                if i.kind in slot.proactive_kinds and i.status.value == "allowed"
            ]
        )
        assert allowed_proactive == []
    finally:
        pool.close()
