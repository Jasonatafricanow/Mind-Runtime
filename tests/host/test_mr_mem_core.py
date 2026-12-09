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
