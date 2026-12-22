"""Security hardening regression suite (P1-37, P2-31, P2-32, P2-33, P3)."""

from __future__ import annotations

import http.server
import re
import socket
import threading
import urllib.request
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from mind_runtime.decision.backends import typesafe
from mind_runtime.decision.port import DecisionModelUnavailable
from mind_runtime.emotional_transition.glm_provider import (
    GLM_URL,
    GLMSemanticProvider,
    _validate_glm_egress,
)
from mind_runtime.emotional_transition.provider import (
    ProviderUnavailableError,
    validate_egress_url,
)
from mind_runtime.host import http_server
from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app
from mind_runtime.host.xiyue_adapter import _interaction_id
from mind_runtime.reality.extraction import OpenAICompatRealityExtractor
from observation_window.web import api as ow_api
from observation_window.web import runtime as ow_runtime
from observation_window.web import server as ow_server

_OW_STATIC_DIR = (
    Path(__file__).resolve().parents[2] / "src" / "observation_window" / "web" / "static"
)
_OW_HTML_FILES = (
    "state.html",
    "causal.html",
    "ledger.html",
    "timeline.html",
    "history.html",
    "overview.html",
    "moments.html",
    "live_trace.html",
)


def _fake_dns(monkeypatch: pytest.MonkeyPatch, ip: str) -> None:
    def _getaddrinfo(host: str, port: object, *args: object, **kwargs: object) -> list[object]:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)


# ===========================================================================
# P1-37: Stored XSS in Observation Window Web UI
# ===========================================================================


@pytest.mark.parametrize("filename", _OW_HTML_FILES)
def test_p1_37_ow_html_has_no_inline_event_handlers_and_hardened_esc(filename: str) -> None:
    html = (_OW_STATIC_DIR / filename).read_text(encoding="utf-8")
    assert re.search(r"\bon[a-z]+\s*=", html, flags=re.IGNORECASE) is None, (
        f"{filename} still contains an inline HTML event handler attribute"
    )
    assert "&#39;" in html, f"{filename} esc() must escape single quotes"
    assert "&quot;" in html, f"{filename} esc() must escape double quotes"


def test_p1_37_ow_pages_emit_csp_nonce_and_nosniff_standalone_and_mounted(tmp_path: Path) -> None:
    app, _ = ow_runtime.build_ow_app_from_db_dir(tmp_path / "ow_db")
    ow_client = TestClient(cast(Any, app))

    nonces: list[str] = []
    for route in ("/", "/moments", "/debug/causal", "/debug/ledger", "/debug/live-trace"):
        resp = ow_client.get(route)
        assert resp.status_code == 200
        assert resp.headers.get("x-content-type-options") == "nosniff"
        csp = resp.headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "object-src 'none'" in csp
        assert "base-uri 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        script_src = next(
            (part.strip() for part in csp.split(";") if part.strip().startswith("script-src")),
            "",
        )
        assert "'unsafe-inline'" not in script_src
        m = re.search(r"'nonce-([A-Za-z0-9_-]+)'", script_src)
        assert m is not None, f"missing CSP script nonce on {route}: {csp!r}"
        nonce = m.group(1)
        nonces.append(nonce)
        assert f'<script nonce="{nonce}">' in resp.text
        assert "<script>" not in resp.text

    # Nonces are generated per response, never static
    assert len(set(nonces)) == len(nonces)

    # Mounted /ow/{agent_id}/ preserves CSP nonce on injected nav shim too
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", mr_mem_in_process=False)
    try:
        host_client = TestClient(create_app(pool))
        mounted = host_client.get("/ow/xiyue/")
        assert mounted.status_code == 200
        assert mounted.headers.get("x-content-type-options") == "nosniff"
        mounted_csp = mounted.headers.get("content-security-policy", "")
        m_mounted = re.search(r"'nonce-([A-Za-z0-9_-]+)'", mounted_csp)
        assert m_mounted is not None
        mounted_nonce = m_mounted.group(1)
        assert "<script>" not in mounted.text
        assert mounted.text.count(f'<script nonce="{mounted_nonce}">') >= 2
    finally:
        pool.close()


@pytest.mark.parametrize(
    ("channel", "session_id", "message_id"),
    [
        ("chat'onclick='alert(1)", "s1", "m1"),
        ("chat", "<script>alert(1)</script>", "m1"),
        ("chat", "s1", "m1');alert(1)//"),
        ("chat/slash", "s1", "m1"),
        ("chat", "s1 with space", "m1"),
        ("chat", "s1", 'm1"onmouseover="x'),
    ],
)
def test_p1_37_interaction_id_and_begin_turn_reject_xss_characters(
    tmp_path: Path, channel: str, session_id: str, message_id: str
) -> None:
    with pytest.raises(ValueError, match="disallowed characters"):
        _interaction_id(channel, session_id, message_id)

    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", mr_mem_in_process=False)
    try:
        client = TestClient(create_app(pool))
        resp = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "hello",
                "channel": channel,
                "session_id": session_id,
                "message_id": message_id,
            },
        )
        assert resp.status_code == 422
        assert list(pool.agent_ids()) == []
    finally:
        pool.close()


# ===========================================================================
# P2-31: SSRF Egress Guard Bypass
# ===========================================================================


def test_p2_31_glm_provider_only_allowlists_default_bigmodel_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default BigModel host passes even when DNS points to VPN/non-global IP
    _fake_dns(monkeypatch, "198.18.0.67")
    _validate_glm_egress(GLM_URL)

    # Non-https default host is rejected
    with pytest.raises(ProviderUnavailableError):
        _validate_glm_egress("http://open.bigmodel.cn/api/paas/v4/chat/completions")

    # Custom endpoint MUST NOT allowlist itself; private/loopback/metadata IPs blocked
    for bad_url, ip in (
        ("https://127.0.0.1/v1/chat/completions", "127.0.0.1"),
        ("https://169.254.169.254/latest/meta-data", "169.254.169.254"),
        ("https://internal.corp/v1/chat/completions", "10.0.0.12"),
        ("https://ipv6-mapped.internal/v1/chat/completions", "::ffff:127.0.0.1"),
    ):
        _fake_dns(monkeypatch, ip)
        with pytest.raises(ProviderUnavailableError):
            _validate_glm_egress(bad_url)
        provider = GLMSemanticProvider(endpoint_url=bad_url, api_key="k")
        with pytest.raises(ProviderUnavailableError):
            provider._classify_with_usage([{"role": "user", "content": "hi"}])

    # Custom public HTTPS endpoint resolves to global IP -> allowed
    _fake_dns(monkeypatch, "93.184.216.34")
    _validate_glm_egress("https://custom.example.com/v1/chat/completions")


def test_p2_31_reality_extractor_blocks_ssrf_and_disables_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def _forbid_opener(*args: object, **kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError("network opener must not be called for blocked URLs")

    monkeypatch.setattr(urllib.request, "build_opener", _forbid_opener)
    for bad_base, ip in (
        ("file:///etc/passwd", "93.184.216.34"),
        ("ftp://example.com/v1", "93.184.216.34"),
        ("http://127.0.0.1:8080/v1", "127.0.0.1"),
        ("http://169.254.169.254/latest", "169.254.169.254"),
        ("https://internal.local/v1", "10.0.0.2"),
    ):
        _fake_dns(monkeypatch, ip)
        extractor = OpenAICompatRealityExtractor(base_url=bad_base, model="m")
        assert extractor.extract("test") == ()
    assert called is False


def test_p2_31_reality_and_typesafe_never_follow_http_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_hit = False

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            nonlocal secret_hit
            if self.path == "/secret":
                secret_hit = True
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"model":"m","answers":{}}')
                return
            self.send_response(302)
            redirect_port = cast(tuple[str, int], self.server.server_address)[1]
            self.send_header("Location", f"http://127.0.0.1:{redirect_port}/secret")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            self.do_POST()

    srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # Allow reaching the local redirect server ONLY to verify _NoRedirect refuses 302
        monkeypatch.setattr(
            "mind_runtime.reality.extraction.validate_egress_url",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            "mind_runtime.decision.backends.typesafe.validate_egress_url",
            lambda *a, **kw: None,
        )
        extractor = OpenAICompatRealityExtractor(base_url=f"http://127.0.0.1:{port}", model="m")
        assert extractor.extract("test") == ()
        with pytest.raises(DecisionModelUnavailable):
            typesafe._http_post_json(f"http://127.0.0.1:{port}/redirect", {}, {}, 2.0)
        assert secret_hit is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_p2_31_typesafe_blocks_ssrf_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    for bad_url, ip in (
        ("file:///etc/passwd", "93.184.216.34"),
        ("http://127.0.0.1:8881/v1", "127.0.0.1"),
        ("http://169.254.169.254/latest/meta-data", "169.254.169.254"),
        ("https://private.internal/v1", "192.168.1.5"),
    ):
        _fake_dns(monkeypatch, ip)
        with pytest.raises(DecisionModelUnavailable):
            typesafe._http_post_json(bad_url, {}, {}, 1.0)
    # Default validate_egress_url still rejects plain http when allowed_schemes not overridden
    _fake_dns(monkeypatch, "93.184.216.34")
    with pytest.raises(ProviderUnavailableError):
        validate_egress_url("http://example.com/v1")


# ===========================================================================
# P2-32: FastAPI Host Fail-Open & Agent Enumeration
# ===========================================================================


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "192.0.2.10", "example.com"])
def test_p2_32_host_main_and_create_app_refuse_unauth_non_loopback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_host: str
) -> None:
    for env_key in (
        "MR_HTTP_TOKEN",
        "MR_HTTP_ADMIN_TOKEN",
        "MR_HTTP_SCOPED_TOKENS_JSON",
        "MR_HTTP_REQUIRE_ADMIN_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)

    with pytest.raises(ValueError, match="non-loopback"):
        http_server.main(["--host", bad_host, "--storage-root", str(tmp_path / "never_created")])
    assert not (tmp_path / "never_created").exists()

    pool = MultiAgentRuntimePool(storage_root=tmp_path / "pool", mr_mem_in_process=False)
    try:
        with pytest.raises(ValueError, match="non-loopback"):
            create_app(pool, host=bad_host)
        # With auth configured, non-loopback is permitted
        assert create_app(pool, host=bad_host, bearer_token="tok-ok") is not None
        # Loopback hosts remain exempt
        for ok_host in ("127.0.0.1", "::1", "localhost"):
            assert create_app(pool, host=ok_host) is not None
    finally:
        pool.close()


def test_p2_32_ow_and_health_prevent_agent_enumeration_and_unauth_leak(tmp_path: Path) -> None:
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", mr_mem_in_process=False)
    try:
        app = create_app(
            pool,
            admin_bearer_token="admin-tok",
            scoped_tokens={
                "tok-xiyue": {"agents": ["xiyue"], "capabilities": ["chat"]},
                "tok-kayla": {"agents": ["kayla"], "capabilities": ["chat"]},
            },
        )
        client = TestClient(app)
        h_admin = {"Authorization": "Bearer admin-tok"}
        h_xiyue = {"Authorization": "Bearer tok-xiyue"}
        h_kayla = {"Authorization": "Bearer tok-kayla"}

        # Materialize both xiyue and kayla
        for aid, hdr in (("xiyue", h_xiyue), ("kayla", h_kayla)):
            r = client.post(
                "/v1/turns/begin",
                headers=hdr,
                json={"agent_id": aid, "message": "hello"},
            )
            assert r.status_code == 200
            client.post(
                "/v1/turns/abort",
                headers=hdr,
                json={"agent_id": aid, "interaction_id": r.json()["interaction_id"]},
            )

        # GET /ow filters agent listing strictly to principal's authorized agents
        ow_xiyue = client.get("/ow", headers=h_xiyue)
        assert ow_xiyue.status_code == 200
        assert [a["agent_id"] for a in ow_xiyue.json()["agents"]] == ["xiyue"]

        ow_kayla = client.get("/ow", headers=h_kayla)
        assert ow_kayla.status_code == 200
        assert [a["agent_id"] for a in ow_kayla.json()["agents"]] == ["kayla"]

        ow_admin = client.get("/ow", headers=h_admin)
        assert ow_admin.status_code == 200
        assert [a["agent_id"] for a in ow_admin.json()["agents"]] == ["kayla", "xiyue"]

        # Unauthenticated /health leaks NO agent names, personas, or internal operational details
        unauth_health = client.get("/health")
        assert unauth_health.status_code == 200
        assert unauth_health.json() == {"status": "ok", "memory_mode": "disabled"}
        assert "agents" not in unauth_health.json()
        assert "agent_status" not in unauth_health.json()

        # Bad or non-ASCII (latin-1) token gets minimal health and 401 on protected routes (no 500!)
        bad_non_ascii_hdr = [(b"authorization", b"Bearer \xe9\xe8")]
        assert client.get("/health", headers=bad_non_ascii_hdr).json() == {
            "status": "ok",
            "memory_mode": "disabled",
        }
        assert client.get("/ow", headers=bad_non_ascii_hdr).status_code == 401

        # Authenticated scoped /health filters agents & agent_status to principal's scope
        scoped_health = client.get("/health", headers=h_xiyue).json()
        assert scoped_health["agents"] == ["xiyue"]
        assert list(scoped_health["agent_status"].keys()) == ["xiyue"]
    finally:
        pool.close()


# ===========================================================================
# P2-33: Standalone Observation Window Auth & Path Check
# ===========================================================================


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "192.0.2.20"])
def test_p2_33_ow_cli_refuses_unauth_non_loopback_and_enforces_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_host: str
) -> None:
    monkeypatch.delenv("OW_HTTP_TOKEN", raising=False)
    with pytest.raises(ValueError, match="non-loopback"):
        ow_runtime.main(["--db-dir", str(tmp_path / "rt"), "--host", bad_host])
    with pytest.raises(ValueError, match="non-loopback"):
        ow_server.main(["--host", bad_host, "--no-demo"])

    # With token configured, non-loopback is accepted
    launched: list[tuple[str, int]] = []

    def _record_run(app: object, host: str, port: int, **kw: object) -> None:
        del app, kw
        launched.append((host, port))

    monkeypatch.setattr("observation_window.web.runtime.uvicorn.run", _record_run)
    monkeypatch.setattr("observation_window.web.server.uvicorn.run", _record_run)

    monkeypatch.setenv("OW_HTTP_TOKEN", "env-ow-secret")
    assert (
        ow_runtime.main(
            ["--db-dir", str(tmp_path / "rt_ok"), "--host", bad_host, "--port", "9001"]
        )
        == 0
    )
    assert ow_server.main(["--host", bad_host, "--port", "9002", "--no-demo"]) == 0
    assert launched == [(bad_host, 9001), (bad_host, 9002)]


def test_p2_33_ow_bearer_auth_and_static_sibling_prefix_traversal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app, _ = ow_runtime.build_ow_app_from_db_dir(tmp_path / "db", bearer_token="ow-secret-123")
    client = TestClient(cast(Any, app))

    for path in ("/", "/api/overview", "/api/states", "/static/style.css"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get(path, headers=[(b"authorization", b"Bearer \xe9\xe8")]).status_code == 401
        ok_hdr = {"Authorization": "Bearer ow-secret-123"}
        assert client.get(path, headers=ok_hdr).status_code == 200

    # Sibling prefix attack: <tmp>/static vs <tmp>/static_secret/leak.txt
    fake_static = tmp_path / "static"
    fake_static.mkdir()
    (fake_static / "ok.txt").write_text("hello", encoding="utf-8")
    sibling_secret = tmp_path / "static_secret"
    sibling_secret.mkdir()
    (sibling_secret / "leak.txt").write_text("TOP_SECRET", encoding="utf-8")

    monkeypatch.setattr(ow_api, "_STATIC_DIR", fake_static)
    open_app, _ = ow_runtime.build_ow_app_from_db_dir(tmp_path / "db2")
    open_client = TestClient(cast(Any, open_app))

    ok_resp = open_client.get("/static/ok.txt")
    assert ok_resp.status_code == 200
    assert ok_resp.headers.get("x-content-type-options") == "nosniff"

    # Attempt to escape into sibling directory sharing the same string prefix
    escape_resp = open_client.get("/static/..%2Fstatic_secret%2Fleak.txt")
    assert escape_resp.status_code in (400, 404)
    assert "TOP_SECRET" not in escape_resp.text


# ===========================================================================
# P3: Working-Tree Privacy Scrub
# ===========================================================================


def test_p3_shadow_backfill_known_names_defaults_empty_and_loads_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mind_runtime.shadow import backfill

    monkeypatch.delenv("MR_SHADOW_KNOWN_NAMES", raising=False)
    assert backfill.load_known_names() == ()

    monkeypatch.setenv("MR_SHADOW_KNOWN_NAMES", "Alice, Bob , ,Carol")
    assert backfill.load_known_names() == ("Alice", "Bob", "Carol")
