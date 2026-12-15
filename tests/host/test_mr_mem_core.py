"""Core HTTP receipts, scope binding and failure boundaries, without model calls."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mind_runtime.integrations.mr_mem_core import MrMemClient, MrMemUnavailable


@pytest.fixture
def service():
    calls = []
    state = {"failure": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body))
            result = ({"success": True, **{k: body[k] for k in
                       ("request_id", "session_id", "user_id")}} if self.path == "/add"
                      else {"data": [{"id": "line:one", "content": "A remembered change"}]})
            raw = json.dumps(result).encode()
            self.send_response(503 if state["failure"] else 200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield MrMemClient(f"http://127.0.0.1:{server.server_port}", "u1"), calls, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_bound_core_add_search_and_failure(service):
    client, calls, state = service
    client.add(request_id="durable-1", session_id="s1",
               messages=[{"role": "user", "content": "A remembered change", "timestamp": 1000}])
    assert client.search("remembered")["data"][0]["id"] == "line:one"
    assert all(body["user_id"] == "u1" for _, body in calls)
    state["failure"] = True
    with pytest.raises(MrMemUnavailable, match="HTTP 503"):
        client.search("remembered")
    with pytest.raises(ValueError, match="exclusive"):
        client.flush()
    assert [path for path, _ in calls] == ["/add", "/search", "/search"]


@pytest.mark.parametrize("url", ["file:///secret", "http://user:secret@localhost", "http://x/path"])
def test_service_origin_rejects_embedded_secrets_and_routes(url):
    with pytest.raises(ValueError):
        MrMemClient(url, "u1")


@pytest.fixture
def raw_service():
    """A core stub whose reply is set per test, so failure shapes are explicit."""
    seen = []
    reply = {"status": 200, "body": b"{}", "headers": {}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen.append((self.path, dict(self.headers), self.rfile.read(length)))
            self.send_response(reply["status"])
            for key, value in reply["headers"].items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(reply["body"])))
            self.end_headers()
            self.wfile.write(reply["body"])

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen, reply
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_token_stays_on_configured_origin_and_vanishing_token_fails_closed(
    raw_service, monkeypatch,
):
    origin, seen, reply = raw_service
    monkeypatch.setenv("MR_MEM_TEST_TOKEN", "secret-token")
    client = MrMemClient(origin, "u1", token_env="MR_MEM_TEST_TOKEN")
    reply.update(status=307, headers={"Location": "http://elsewhere.invalid/search"})
    with pytest.raises(MrMemUnavailable, match="HTTP 307"):
        client.search("anything")
    assert len(seen) == 1 and seen[0][1]["Authorization"] == "Bearer secret-token"
    monkeypatch.delenv("MR_MEM_TEST_TOKEN")
    with pytest.raises(MrMemUnavailable, match="authentication"):
        client.search("anything")
    assert len(seen) == 1
    with pytest.raises(ValueError, match="authentication"):
        MrMemClient(origin, "u1", token_env="MR_MEM_TEST_TOKEN")


@pytest.mark.parametrize("body", [
    b"not json",
    b"[]",
    b'{"data": {"id": "x"}}',
    b'{"data": [{"id": " ", "content": "blank id"}]}',
    b'{"data": [{"id": "line:x"}]}',
])
def test_malformed_search_reply_is_unavailable_not_empty_memory(raw_service, body):
    origin, _, reply = raw_service
    reply["body"] = body
    with pytest.raises(MrMemUnavailable):
        MrMemClient(origin, "u1").search("anything")


def test_add_receipt_for_another_scope_is_rejected(raw_service):
    origin, _, reply = raw_service
    reply["body"] = json.dumps({"success": True, "request_id": "r1",
                                "session_id": "s1", "user_id": "u2"}).encode()
    with pytest.raises(MrMemUnavailable, match="receipt"):
        MrMemClient(origin, "u1").add(request_id="r1", session_id="s1",
                                      messages=[{"role": "user", "content": "x"}])


def test_unreachable_core_is_unavailable():
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_port
    server.server_close()
    with pytest.raises(MrMemUnavailable, match="transport"):
        MrMemClient(f"http://127.0.0.1:{port}", "u1", timeout=2).search("anything")


def test_policy_headers_as_of_discover_and_purge(raw_service):
    origin, seen, reply = raw_service
    client = MrMemClient(origin, "u1")
    assert client.policy_profile == "production_assistant"
    assert client.search_mode == "path_a"
    assert client.read_profile == "elastic"

    reply["body"] = json.dumps({"data": [{"id": "line:1", "content": "ok"}]}).encode()
    client.search("hello", top_k=5, as_of="2026-12-09T08:00:00+00:00")
    path, headers, raw_body = seen[-1]
    lower_headers = {k.lower(): v for k, v in headers.items()}
    assert path == "/search"
    assert lower_headers["x-mrmem-policy-profile"] == "production_assistant"
    assert lower_headers["x-mrmem-search-mode"] == "path_a"
    parsed_body = json.loads(raw_body)
    assert parsed_body == {
        "user_id": "u1",
        "query": "hello",
        "top_k": 5,
        "profile": "elastic",
        "as_of": "2026-12-09T08:00:00+00:00",
    }

    baseline_client = MrMemClient(origin, "u1", search_mode="baseline")
    baseline_client.search("hello", top_k=5)
    assert "profile" not in json.loads(seen[-1][2])

    unprofiled_client = MrMemClient(origin, "u1", read_profile=None)
    unprofiled_client.search("hello", top_k=5)
    assert "profile" not in json.loads(seen[-1][2])

    reply["body"] = json.dumps({"mode": "query", "data": [{"id": "sb:1"}]}).encode()
    disc = client.discover("underlying pattern", top_k=2, as_of="2026-12-09T08:00:00+00:00")
    assert disc["data"] == [{"id": "sb:1"}]
    d_path, _, d_raw = seen[-1]
    assert d_path == "/discover"
    assert json.loads(d_raw) == {
        "user_id": "u1",
        "query": "underlying pattern",
        "top_k": 2,
        "as_of": "2026-12-09T08:00:00+00:00",
    }

    reply["body"] = json.dumps(
        {"status": "ok", "user_id": "u1", "purged_records": 2, "purged_memories": 1}
    ).encode()
    purged = client.purge(session_id="s-1", record_ids=["r1:0", "r1:1"])
    assert purged["purged_records"] == 2
    p_path, _, p_raw = seen[-1]
    assert p_path == "/admin/purge"
    assert json.loads(p_raw) == {
        "user_id": "u1",
        "session_id": "s-1",
        "record_ids": ["r1:0", "r1:1"],
    }

    with pytest.raises(ValueError, match="policy_profile"):
        MrMemClient(origin, "u1", policy_profile="invalid")
    with pytest.raises(ValueError, match="search_mode"):
        MrMemClient(origin, "u1", search_mode="invalid")
    with pytest.raises(ValueError, match="read_profile"):
        MrMemClient(origin, "u1", read_profile="invalid")


def test_admin_token_env_used_for_purge_and_flush_with_fallback(raw_service, monkeypatch):
    origin, seen, reply = raw_service
    monkeypatch.setenv("MR_MEM_USER_TOK", "user-secret")
    monkeypatch.setenv("MR_MEM_ADMIN_TOK", "admin-secret")

    client = MrMemClient(
        origin,
        "u1",
        token_env="MR_MEM_USER_TOK",
        admin_token_env="MR_MEM_ADMIN_TOK",
        exclusive_instance=True,
    )
    reply["body"] = json.dumps({"data": [{"id": "line:1", "content": "ok"}]}).encode()
    client.search("hello")
    assert seen[-1][1]["Authorization"] == "Bearer user-secret"

    reply["body"] = json.dumps({"status": "ok", "purged_records": 1}).encode()
    client.purge(session_id="s-1")
    assert seen[-1][0] == "/admin/purge"
    assert seen[-1][1]["Authorization"] == "Bearer admin-secret"

    reply["body"] = json.dumps({"status": "ok", "windows": 0}).encode()
    client.flush()
    assert seen[-1][0] == "/admin/flush"
    assert seen[-1][1]["Authorization"] == "Bearer admin-secret"

    # Fallback to token_env when admin_token_env is None
    fallback = MrMemClient(
        origin, "u1", token_env="MR_MEM_USER_TOK", exclusive_instance=True
    )
    fallback.purge(session_id="s-1")
    assert seen[-1][1]["Authorization"] == "Bearer user-secret"
    fallback.flush()
    assert seen[-1][1]["Authorization"] == "Bearer user-secret"

    # Vanishing admin token fails closed (never downgrades silently to user token)
    monkeypatch.delenv("MR_MEM_ADMIN_TOK")
    with pytest.raises(MrMemUnavailable, match="authentication"):
        client.purge(session_id="s-1")
    with pytest.raises(ValueError, match="admin authentication"):
        MrMemClient(origin, "u1", admin_token_env="MR_MEM_ADMIN_TOK")


def test_truespan_search_ranks_by_z_score_preserves_dag_and_restores_chronology(raw_service):
    origin, _, reply = raw_service
    client = MrMemClient(origin, "demo:companion", api_mode="truespan_v41")

    # Chronological TrueSpan response where early low-z June blocks precede high-z Dec hits
    reply["body"] = json.dumps(
        {
            "engine_mode": "truespan_v41",
            "abstained": False,
            "summaries": [
                {
                    "global_id": "N10",
                    "session_id": "s1",
                    "text": "6月低相关早期记录",
                    "timestamp": "2026-06-05T10:00:00Z",
                    "z_score": 3.1,
                    "updated_by": [],
                    "conflict_with": [],
                },
                {
                    "global_id": "N11",
                    "session_id": "s1",
                    "text": "6月另一条噪音记录",
                    "timestamp": "2026-06-06T10:00:00Z",
                    "z_score": 3.4,
                    "updated_by": [],
                    "conflict_with": [],
                },
                {
                    "global_id": "N1205",
                    "session_id": "s2",
                    "text": "MR 慢状态与快状态早期拆解前置设定",
                    "timestamp": "2026-10-12T10:00:00Z",
                    "z_score": 1.87,  # low standalone z, but DAG ancestor of N2676!
                    "updated_by": ["N2676"],
                    "conflict_with": [],
                },
                {
                    "global_id": "N2676",
                    "session_id": "s3",
                    "text": "MR 慢状态与快状态后来调整了衰减与情感浓度曲线",
                    "timestamp": "2026-12-13T10:00:00Z",
                    "z_score": 9.65,
                    "updated_by": [],
                    "conflict_with": [],
                },
                {
                    "global_id": "N2700",
                    "session_id": "s4",
                    "text": "最新 MR 慢状态复盘",
                    "timestamp": "2026-12-14T10:00:00Z",
                    "z_score": 6.80,
                    "updated_by": [],
                    "conflict_with": [],
                },
            ],
            "spans": [],
            "data": [],
        }
    ).encode("utf-8")

    res = client.search("MR的慢状态和快状态后来怎么调整了", top_k=3)
    ids = [row["id"] for row in res["data"]]
    # Picks N2676 (z=9.65) + DAG ancestor N1205 (z=1.87) + N2700 (z=6.80), chronologically
    assert ids == ["sb:N1205", "sb:N2676", "sb:N2700"]

    # Abstained TrueSpan response returns empty data cleanly
    reply["body"] = json.dumps(
        {
            "engine_mode": "truespan_v41",
            "abstained": True,
            "summaries": [],
            "spans": [],
            "data": [],
        }
    ).encode("utf-8")
    abstained = client.search("火星殖民 量子超导", top_k=5)
    assert abstained["data"] == []

    # Recency cue boosts recent food record for "昨天晚上吃了什么"
    reply["body"] = json.dumps(
        {
            "engine_mode": "truespan_v41",
            "abstained": False,
            "summaries": [
                {
                    "global_id": "N1664",
                    "session_id": "s1",
                    "text": "9月吃过的一顿晚饭",
                    "timestamp": "2026-09-10T12:00:00Z",
                    "z_score": 6.2,
                    "updated_by": [],
                    "conflict_with": [],
                },
                {
                    "global_id": "N2692",
                    "session_id": "s2",
                    "text": "晚餐吃了咖喱五花肉土豆饭和菠菜炒蛋",
                    "timestamp": "2026-12-14T15:55:00Z",
                    "z_score": 4.8,
                    "updated_by": [],
                    "conflict_with": [],
                },
            ],
            "spans": [],
            "data": [],
        }
    ).encode("utf-8")
    recency = client.search("昨天晚上吃了什么", top_k=1)
    assert [row["id"] for row in recency["data"]] == ["sb:N2692"]

    # Causal episode chains via `after` and `continued_by` are preserved intact
    reply["body"] = json.dumps(
        {
            "engine_mode": "truespan_v41",
            "abstained": False,
            "summaries": [
                {
                    "global_id": "N100",
                    "session_id": "s1",
                    "text": "上集：先确定了整体方案",
                    "timestamp": "2026-11-01T10:00:00Z",
                    "z_score": 2.1,
                    "continued_by": ["N101"],
                },
                {
                    "global_id": "N101",
                    "session_id": "s1",
                    "text": "中集：上线压测命中锚点",
                    "timestamp": "2026-11-02T10:00:00Z",
                    "z_score": 9.8,
                    "after": ["N100"],
                    "continued_by": ["N102"],
                },
                {
                    "global_id": "N102",
                    "session_id": "s1",
                    "text": "下集：最终回滚与二次修复结果",
                    "timestamp": "2026-11-03T10:00:00Z",
                    "z_score": 2.3,
                    "after": ["N101"],
                },
                {
                    "global_id": "N200",
                    "session_id": "s2",
                    "text": "无关的高分单点干扰",
                    "timestamp": "2026-11-05T10:00:00Z",
                    "z_score": 6.5,
                },
            ],
            "spans": [],
            "data": [],
        }
    ).encode("utf-8")
    chain_res = client.search("压测方案后续", top_k=3)
    assert [row["id"] for row in chain_res["data"]] == ["sb:N100", "sb:N101", "sb:N102"]


def test_truespan_search_time_window_and_include_noop_passthrough(raw_service):
    origin, seen, reply = raw_service
    client = MrMemClient(origin, "u1", api_mode="truespan_v41")
    reply["body"] = json.dumps(
        {
            "engine_mode": "truespan_v41",
            "retrieval_mode": "time_window",
            "abstained": False,
            "summaries": [],
            "spans": [
                {
                    "span_id": "M1.1",
                    "speaker": "user",
                    "timestamp": "2026-12-15T04:10:00Z",
                    "full_text": "晚安宝宝",
                    "is_noop": True,
                }
            ],
            "data": [],
        }
    ).encode("utf-8")

    with pytest.raises(ValueError, match="include_noop=True"):
        client.truespan_search("晚安", include_noop=True)

    res = client.truespan_search(
        "",
        time_from="2026-12-15T00:00:00Z",
        time_to="2026-12-15T04:30:00Z",
        include_spans=True,
        include_noop=True,
        overview_mode="off",
    )
    assert res["retrieval_mode"] == "time_window"
    assert len(res["spans"]) == 1
    assert len(seen) == 1
    sent_path, _, sent_raw = seen[0]
    sent_body = json.loads(sent_raw.decode("utf-8"))
    assert sent_path == "/v1/memory/search"
    assert sent_body["query"] == ""
    assert sent_body["time_from"] == "2026-12-15T00:00:00Z"
    assert sent_body["time_to"] == "2026-12-15T04:30:00Z"
    assert sent_body["include_noop"] is True
    assert sent_body["overview_mode"] == "off"
