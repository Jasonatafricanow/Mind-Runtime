"""Deterministic fault-injection matrix for Mind-Runtime v0.2 resilience & productization.

Covers:
- Matrix 1 (P1·01 + P2·07): Proactive delivery authorization stub & cross-restart idempotent
  reconciliation + explicit UTC delivered_at cross-midnight quota accuracy.
- Matrix 3 (P1·04): Turn memory disconnect -> durable MemorySyncOutbox -> idempotent replay.
- Matrix 4 (P1·05): Inbound chat/proactive vs memory.admin auth separation + scoped tokens.
- Matrix 7 (P2·10): RFC 8089 SQLite read-only URI on paths with `#`, spaces, and `%`, plus
  os.link fallback and PermissionError -> HTTP 503 separation.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from mind_runtime.contracts import IntentStatus
from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app
from mind_runtime.shadow.legacy_reader import _ro_connect
from mind_runtime.storage_uri import link_or_exclusive_copy, sqlite_readonly_uri
from observation_window.live_runtime_trace import LiveRuntimeTraceCollector
from observation_window.transient_trace_journal import TransientTraceJournal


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


def _make_wake_payload(wake_id: str, woken_at: str) -> dict:
    return {
        "wake_id": wake_id,
        "runtime_id": "agent_a",
        "intent_id": f"intent-{wake_id}",
        "action_type": "proactive_message",
        "policy_decision_ref": f"pol-{wake_id}",
        "interaction_id": f"ix-{wake_id}",
        "woken_at": woken_at,
        "reason": "proactive_intent_allowed",
        "intent_version": 1,
    }


def test_matrix1_proactive_cross_restart_idempotency_and_delivered_at(tmp_path: Path) -> None:
    """P1·01 + P2·07: tick -> begin -> guard -> restart -> commit -> restart -> replay."""
    delivered_at = "2026-12-09T16:05:00+00:00"  # 00:05 next day Asia/Shanghai

    # Phase 1: tick -> begin -> guard (persists authorization stub).
    # Use a daytime Shanghai tick on Dec 9, then deliver across midnight.
    tick_at = "2026-12-09T10:00:00+00:00"  # 18:00 Asia/Shanghai
    pool1 = MultiAgentRuntimePool(tmp_path / "agents", mr_mem_in_process=False)
    try:
        client1 = TestClient(create_app(pool1))
        b0 = client1.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "刚跟你聊完开心多了，对了你周末想去爬山吗？",
                "channel": "chat",
                "session_id": "s-pro",
                "message_id": "m-1",
                "occurred_at": "2026-12-08T02:00:00+00:00",
            },
        )
        assert b0.status_code == 200, b0.text
        c0 = client1.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b0.json()["interaction_id"],
                "raw_body_response": "周末如果天气好可以一起去呀。",
            },
        )
        assert c0.status_code == 200, c0.text

        r_tick = client1.post("/v1/ticks", json={"agent_id": "xiyue", "now": tick_at})
        assert r_tick.status_code == 200
        wake = r_tick.json()["wake"]
        assert wake is not None, r_tick.json()
        wake_id = wake["wake_id"]

        r_begin = client1.post(
            "/v1/proactive/begin",
            json={"agent_id": "xiyue", "wake": wake},
        )
        assert r_begin.status_code == 200, r_begin.text
        r_guard = client1.post(
            "/v1/proactive/guard",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "raw_body_response": "Hey, just checking in on how your evening went.",
            },
        )
        assert r_guard.status_code == 200, r_guard.text
        assert r_guard.json()["ok"] is True
    finally:
        pool1.close()

    # Phase 2: MR restarts (in-memory pending_proactive is EMPTY) -> commit succeeds via stub
    pool2 = MultiAgentRuntimePool(tmp_path / "agents", mr_mem_in_process=False)
    try:
        client2 = TestClient(create_app(pool2))

        # Unknown wake_id MUST still be rejected with 409 unknown_wake_id
        r_unknown = client2.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": "wake-never-authorized",
                "delivery_receipt_id": "wb:dlv-x:tg:1:1",
                "channel": "telegram",
            },
        )
        assert r_unknown.status_code == 409
        assert "unknown_wake_id" in r_unknown.json()["detail"]["reason_codes"]

        # Authorized wake_id recovers after restart and records exact delivered_at
        r_commit = client2.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "delivery_receipt_id": "wb:dlv-1:tg:100:200",
                "channel": "telegram",
                "delivered_at": delivered_at,
            },
        )
        assert r_commit.status_code == 200
        body = r_commit.json()
        assert body["ok"] is True
        assert body["committed_at"] == delivered_at
    finally:
        pool2.close()

    # Phase 3: MR restarts again -> same receipt replays 200; conflicting -> 409
    pool3 = MultiAgentRuntimePool(tmp_path / "agents", mr_mem_in_process=False)
    try:
        client3 = TestClient(create_app(pool3))
        r_replay = client3.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "delivery_receipt_id": "wb:dlv-1:tg:100:200",
                "channel": "telegram",
                "delivered_at": delivered_at,
            },
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["status"] == "already_processed"
        assert r_replay.json()["committed_at"] == delivered_at

        r_conflict = client3.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "delivery_receipt_id": "wb:dlv-1:tg:100:999",
                "channel": "telegram",
            },
        )
        assert r_conflict.status_code == 409
        assert "conflicting_delivery_receipt_id" in r_conflict.json()["detail"]["reason_codes"]

        # Verify 1 receipt row and cross-midnight Shanghai quota reflects delivered_at (Dec 10)
        slot = pool3.get_slot("xiyue")
        receipts = slot.run(slot.proactive_ledger.list_receipts)
        assert len(receipts) == 1
        facts = dict(
            slot.run(
                lambda: slot.proactive_ledger.policy_facts(
                    fact_backend=slot.fact_backend,
                    active_turn=False,
                    now=datetime(2026, 12, 9, 16, 10, tzinfo=UTC),  # 00:10 Dec 10 Shanghai
                    timezone_name="Asia/Shanghai",
                )
            )
        )
        assert facts["counter.proactive_sent_today"] == "1"
        assert facts["counter.unanswered_proactive_count"] == "1"

        # Case A (dual-DB convergence): intents.sqlite must also reach COMPLETED after restart
        intent_id = wake["intent_id"]
        intent_history = slot.run(
            lambda: slot.intent_lifecycle.backend.history(slot.user_scope, intent_id)
        )
        assert intent_history[-1].status is IntentStatus.COMPLETED
    finally:
        pool3.close()


def test_matrix1a_receipt_short_circuit_converges_unsettled_intent_completed(
    tmp_path: Path,
) -> None:
    """Case A (Step 1 replay): receipt exists while intents.sqlite is still ALLOWED -> COMPLETED."""
    tick_at = "2026-12-09T10:00:00+00:00"
    delivered_at = "2026-12-09T10:05:00+00:00"

    pool1 = MultiAgentRuntimePool(tmp_path / "agents", mr_mem_in_process=False)
    try:
        client1 = TestClient(create_app(pool1))
        b0 = client1.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "刚跟你聊完开心多了，对了你周末想去爬山吗？",
                "channel": "chat",
                "session_id": "s-pro-a",
                "message_id": "m-a1",
                "occurred_at": "2026-12-08T02:00:00+00:00",
            },
        )
        assert b0.status_code == 200, b0.text
        c0 = client1.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b0.json()["interaction_id"],
                "raw_body_response": "周末如果天气好可以一起去呀。",
            },
        )
        assert c0.status_code == 200, c0.text
        r_tick = client1.post("/v1/ticks", json={"agent_id": "xiyue", "now": tick_at})
        assert r_tick.status_code == 200
        wake = r_tick.json()["wake"]
        assert wake is not None
        wake_id = wake["wake_id"]
        intent_id = wake["intent_id"]

        r_begin = client1.post(
            "/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wake}
        )
        assert r_begin.status_code == 200
        r_guard = client1.post(
            "/v1/proactive/guard",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "raw_body_response": "Checking in on your weekend hike plans.",
            },
        )
        assert r_guard.status_code == 200 and r_guard.json()["ok"] is True

        # Simulate crash right after ledger record_delivery before intents.sqlite settled
        slot1 = pool1.get_slot("xiyue")
        slot1.run(
            lambda: slot1.proactive_ledger.record_delivery(
                wake_id=wake_id,
                agent_id="xiyue",
                intent_id=intent_id,
                action_type=wake["action_type"],
                prose="Checking in on your weekend hike plans.",
                delivery_receipt_id="wb:dlv-a:tg:1:1",
                channel="telegram",
                committed_at=datetime.fromisoformat(delivered_at).astimezone(UTC),
            )
        )
        hist_before = slot1.run(
            lambda: slot1.intent_lifecycle.backend.history(slot1.user_scope, intent_id)
        )
        assert hist_before[-1].status is IntentStatus.ALLOWED
    finally:
        pool1.close()

    # Restart -> Step 1 receipt replay must converge intents.sqlite ALLOWED -> COMPLETED
    pool2 = MultiAgentRuntimePool(tmp_path / "agents", mr_mem_in_process=False)
    try:
        client2 = TestClient(create_app(pool2))
        r_replay = client2.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "delivery_receipt_id": "wb:dlv-a:tg:1:1",
                "channel": "telegram",
                "delivered_at": delivered_at,
            },
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["status"] == "already_processed"

        slot2 = pool2.get_slot("xiyue")
        hist_after = slot2.run(
            lambda: slot2.intent_lifecycle.backend.history(slot2.user_scope, intent_id)
        )
        assert hist_after[-1].status is IntentStatus.COMPLETED
    finally:
        pool2.close()


def test_matrix1b_proactive_abort_cross_restart_settles_intent_superseded(
    tmp_path: Path,
) -> None:
    """Case B: guard -> restart -> abort advances intents.sqlite to SUPERSEDED."""
    tick_at = "2026-12-09T10:00:00+00:00"

    pool1 = MultiAgentRuntimePool(tmp_path / "agents", mr_mem_in_process=False)
    try:
        client1 = TestClient(create_app(pool1))
        b0 = client1.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "刚跟你聊完开心多了，对了你周末想去爬山吗？",
                "channel": "chat",
                "session_id": "s-pro-b",
                "message_id": "m-b1",
                "occurred_at": "2026-12-08T02:00:00+00:00",
            },
        )
        assert b0.status_code == 200, b0.text
        c0 = client1.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b0.json()["interaction_id"],
                "raw_body_response": "周末如果天气好可以一起去呀。",
            },
        )
        assert c0.status_code == 200, c0.text

        r_tick = client1.post("/v1/ticks", json={"agent_id": "xiyue", "now": tick_at})
        assert r_tick.status_code == 200
        wake = r_tick.json()["wake"]
        assert wake is not None
        wake_id = wake["wake_id"]
        intent_id = wake["intent_id"]

        r_begin = client1.post(
            "/v1/proactive/begin", json={"agent_id": "xiyue", "wake": wake}
        )
        assert r_begin.status_code == 200
        r_guard = client1.post(
            "/v1/proactive/guard",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "raw_body_response": "Hey, checking in about the weekend.",
            },
        )
        assert r_guard.status_code == 200 and r_guard.json()["ok"] is True

        slot1 = pool1.get_slot("xiyue")
        hist_before = slot1.run(
            lambda: slot1.intent_lifecycle.backend.history(slot1.user_scope, intent_id)
        )
        assert hist_before[-1].status is IntentStatus.ALLOWED
    finally:
        pool1.close()

    # Restart -> abort must settle both proactive_ledger (aborted) and intents.sqlite (SUPERSEDED)
    pool2 = MultiAgentRuntimePool(tmp_path / "agents", mr_mem_in_process=False)
    try:
        client2 = TestClient(create_app(pool2))
        r_abort = client2.post(
            "/v1/proactive/abort",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "reason": "delivery_channel_failed",
            },
        )
        assert r_abort.status_code == 200, r_abort.text
        assert r_abort.json()["ok"] is True
        assert r_abort.json()["status"] == "aborted"

        slot2 = pool2.get_slot("xiyue")
        auth_row = slot2.run(lambda: slot2.proactive_ledger.get_authorization(wake_id))
        assert auth_row is not None and auth_row["status"] == "aborted"
        hist_after = slot2.run(
            lambda: slot2.intent_lifecycle.backend.history(slot2.user_scope, intent_id)
        )
        assert hist_after[-1].status is IntentStatus.SUPERSEDED

        # Idempotent replay of abort stays 200 already_processed and commit is rejected with 409
        r_abort2 = client2.post(
            "/v1/proactive/abort",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "reason": "delivery_channel_failed",
            },
        )
        assert r_abort2.status_code == 200
        assert r_abort2.json()["status"] == "already_processed"

        r_commit_after_abort = client2.post(
            "/v1/proactive/commit",
            json={
                "agent_id": "xiyue",
                "wake_id": wake_id,
                "delivery_receipt_id": "wb:dlv-b:tg:1:1",
                "channel": "telegram",
            },
        )
        assert r_commit_after_abort.status_code == 409
        assert "wake_already_aborted" in r_commit_after_abort.json()["detail"]["reason_codes"]
    finally:
        pool2.close()


def test_matrix3_memory_disconnect_durable_outbox_and_idempotent_replay(
    tmp_path: Path, monkeypatch
) -> None:
    """P1·04: MR-Mem down during /v1/turns/commit -> queued -> restart MR -> sync delivers once."""
    state = {"fail": True, "adds": []}

    class _MockMrMem(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return None

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path == "/search":
                raw = json.dumps({"data": []}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/add":
                if state["fail"]:
                    self.send_response(503)
                    self.end_headers()
                    return
                state["adds"].append(body)
                resp = {
                    "success": True,
                    "request_id": body["request_id"],
                    "user_id": body["user_id"],
                    "session_id": body["session_id"],
                    "blocks": 1,
                }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockMrMem)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    mrmem_url = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")  # also proves ProxyHandler({}) bypass!

    try:
        pool1 = MultiAgentRuntimePool(tmp_path, mr_mem_url=mrmem_url)
        try:
            client1 = TestClient(create_app(pool1))
            b = client1.post(
                "/v1/turns/begin",
                json={"agent_id": "agent_a", "message": "I moved to Kyoto today."},
            )
            assert b.status_code == 200
            ix_id = b.json()["interaction_id"]

            c = client1.post(
                "/v1/turns/commit",
                json={
                    "agent_id": "agent_a",
                    "interaction_id": ix_id,
                    "raw_body_response": "Congratulations on moving to Kyoto!",
                },
            )
            assert c.status_code == 200
            cj = c.json()
            assert cj["ok"] is True
            assert cj["memory_sync_status"] == "queued"
            assert cj["memory_receipts"] == []
            assert cj["memory_request_id"] == f"mr-turn:agent_a:{ix_id}"

            st = client1.get("/v1/agents/agent_a/status")
            assert st.status_code == 200
            assert st.json()["pending_memory_sync_count"] == 1
        finally:
            pool1.close()

        # Recover MR-Mem and restart Mind-Runtime
        state["fail"] = False
        pool2 = MultiAgentRuntimePool(tmp_path, mr_mem_url=mrmem_url)
        try:
            client2 = TestClient(create_app(pool2))
            sync_res = client2.post("/v1/agents/agent_a/memory/sync")
            assert sync_res.status_code == 200
            assert sync_res.json()["synced"] == 1
            assert sync_res.json()["pending"] == 0

            # Second sync is a no-op (no duplicate writes)
            sync_res2 = client2.post("/v1/agents/agent_a/memory/sync")
            assert sync_res2.json()["synced"] == 0
            assert len(state["adds"]) == 1
            assert state["adds"][0]["request_id"] == f"mr-turn:agent_a:{ix_id}"
            assert [m["role"] for m in state["adds"][0]["messages"]] == ["user", "assistant"]
        finally:
            pool2.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_matrix4_inbound_admin_auth_separation_and_permission_503(tmp_path: Path) -> None:
    """P1·05 + MR-4: regular bearer cannot purge; scoped admin enforces agent_id; OS perm -> 503."""
    pool = MultiAgentRuntimePool(
        tmp_path,
        mr_mem_in_process=False,
        allowed_agents=frozenset({"agent_a", "agent_b"}),
    )
    app = create_app(
        pool,
        bearer_token="chat-tok",
        admin_bearer_token="admin-tok",
        scoped_tokens={
            "agent-a-admin": {
                "agents": ["agent_a"],
                "capabilities": ["chat", "proactive", "memory.admin"],
            }
        },
        require_separate_admin=True,
    )
    try:
        client = TestClient(app)
        # Missing token -> 401
        assert client.post("/v1/agents/agent_a/memory/purge").status_code == 401
        # Regular chat token works on chat endpoints...
        r_begin = client.post(
            "/v1/turns/begin",
            headers={"Authorization": "Bearer chat-tok"},
            json={"agent_id": "agent_a", "message": "hello"},
        )
        assert r_begin.status_code == 200
        # ...but is rejected with 403 on memory/purge and memory/sync
        r_purge_chat = client.post(
            "/v1/agents/agent_a/memory/purge",
            headers={"Authorization": "Bearer chat-tok"},
        )
        assert r_purge_chat.status_code == 403
        assert r_purge_chat.json()["detail"] == "admin_capability_required"

        # Scoped agent_a admin cannot purge agent_b (403 agent_scope_forbidden)
        r_cross = client.post(
            "/v1/agents/agent_b/memory/purge",
            headers={"Authorization": "Bearer agent-a-admin"},
        )
        assert r_cross.status_code == 403
        assert r_cross.json()["detail"] == "agent_scope_forbidden"

        # Scoped agent_a admin CAN hit agent_a/memory/sync (200)
        r_sync = client.post(
            "/v1/agents/agent_a/memory/sync",
            headers={"Authorization": "Bearer agent-a-admin"},
        )
        assert r_sync.status_code == 200

        # Pool allowed_agents denial -> 403; underlying OS PermissionError -> 503
        r_disallowed = client.get(
            "/v1/agents/agent_c/status",
            headers={"Authorization": "Bearer admin-tok"},
        )
        assert r_disallowed.status_code == 403

        with mock.patch.object(pool, "get_slot", side_effect=PermissionError("chmod denied")):
            r_os_perm = client.get(
                "/v1/agents/agent_a/status",
                headers={"Authorization": "Bearer admin-tok"},
            )
            assert r_os_perm.status_code == 503
            assert r_os_perm.json()["detail"] == "agent_storage_permission_error"
    finally:
        pool.close()


def test_matrix7_special_char_path_sqlite_uri_and_link_fallback(tmp_path: Path) -> None:
    """P2·10 + MR-4: `#`, space, `%` paths open read-only via RFC 8089 URI; os.link fallback."""
    special_dir = tmp_path / "run #1 (test) %20"
    special_dir.mkdir(parents=True, exist_ok=True)

    facts_db = special_dir / "facts.sqlite"
    with sqlite3.connect(facts_db) as con:
        con.execute("CREATE TABLE interactions (interaction_id TEXT PRIMARY KEY, status TEXT)")
        con.execute("INSERT INTO interactions VALUES ('ix-special', 'committed')")

    uri = sqlite_readonly_uri(facts_db)
    assert "%23" in uri
    assert "%20" in uri
    assert "%2520" in uri

    # Verify LiveRuntimeTraceCollector, legacy_reader, and TransientTraceJournal all read cleanly
    tracer = LiveRuntimeTraceCollector()
    assert tracer._get_latest_interaction_status(str(facts_db), "ix-special") == "committed"

    with _ro_connect(facts_db) as ro_con:
        row = ro_con.execute(
            "SELECT status FROM interactions WHERE interaction_id = 'ix-special'"
        ).fetchone()
        assert row is not None and row["status"] == "committed"

    trace_db = special_dir / "observation_trace.sqlite"
    journal = TransientTraceJournal(trace_db)
    with journal._get_connection(readonly=True) as ro_t:
        assert ro_t.execute("SELECT 1").fetchone()[0] == 1

    # Verify link_or_exclusive_copy falls back on PermissionError and keeps FileExistsError
    src = special_dir / "src.bin"
    dst = special_dir / "dst.bin"
    src.write_bytes(b"immutable-artifact-v1")
    with mock.patch("os.link", side_effect=PermissionError(1, "hardlink disallowed")):
        link_or_exclusive_copy(src, dst)
        assert dst.read_bytes() == b"immutable-artifact-v1"
        try:
            link_or_exclusive_copy(src, dst)
        except FileExistsError:
            pass
        else:
            raise AssertionError("expected FileExistsError when target already exists")
