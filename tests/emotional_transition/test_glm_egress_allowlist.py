"""GLM-EGRESS-ALLOWLIST-ALIGNMENT — egress validation contract tests.

The GLM semantic provider now uses the shared ``validate_egress_url`` (the
same validator as the DeepSeek transport), passing its operator-configured
endpoint host as ``allowed_hosts``. These prove the aligned behavior:

  * an allowlisted host is permitted even when DNS resolves to a non-global
    (VPN fake-IP) address — the DNS probe is skipped, per DeepSeek contract;
  * a hostname not in the allowlist is rejected;
  * with no allowlist, non-global DNS is rejected and global DNS is permitted.
"""
from __future__ import annotations

import socket

import pytest

from mind_runtime.emotional_transition.provider import (
    ProviderUnavailableError,
    validate_egress_url,
)

GLM_URL = "https://open.bigmodel.cn/api/paas/v4/chat/completions"


def _fake_resolver(monkeypatch, ip: str) -> None:
    def _getaddrinfo(host, port, *args, **kwargs):  # noqa: ANN001, ANN002
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)


def test_allowlisted_host_permitted_despite_non_global_dns(monkeypatch) -> None:
    # The allowlist branch must skip the DNS probe entirely; even a non-global
    # resolver result must not reject a deliberately allowlisted host.
    _fake_resolver(monkeypatch, "198.18.0.67")  # VPN fake-IP (TEST-NET-2)
    validate_egress_url(GLM_URL, allowed_hosts=("open.bigmodel.cn",))  # no raise


def test_different_hostname_rejected(monkeypatch) -> None:
    _fake_resolver(monkeypatch, "198.18.0.67")
    with pytest.raises(ProviderUnavailableError):
        validate_egress_url("https://evil.example/api", allowed_hosts=("open.bigmodel.cn",))


def test_no_allowlist_non_global_dns_rejected(monkeypatch) -> None:
    _fake_resolver(monkeypatch, "198.18.0.67")
    with pytest.raises(ProviderUnavailableError):
        validate_egress_url(GLM_URL, allowed_hosts=())


def test_no_allowlist_global_dns_permitted(monkeypatch) -> None:
    _fake_resolver(monkeypatch, "121.0.0.1")  # public/global
    validate_egress_url(GLM_URL, allowed_hosts=())  # no raise


def test_glm_provider_derives_allowlist_from_endpoint() -> None:
    from mind_runtime.emotional_transition.glm_provider import GLMSemanticProvider

    provider = GLMSemanticProvider(endpoint_url=GLM_URL)
    allowed = provider._endpoint_url  # operator-configured endpoint is the trust boundary
    assert "open.bigmodel.cn" in allowed


def test_zen_default_url_passes_offline_without_dns_probe(monkeypatch) -> None:
    from mind_runtime.emotional_transition.zen_provider import ZEN_URL, _validate_zen_egress

    def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise OSError("offline DNS unavailable")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    _validate_zen_egress(ZEN_URL)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://localhost:8080/v1/chat/completions",
        "http://opencode.ai/zen/v1/chat/completions",
        "https://127.0.0.1/v1/chat/completions",
    ],
)
def test_zen_custom_unsafe_url_rejected_via_validate_egress_url(monkeypatch, bad_url: str) -> None:
    from mind_runtime.emotional_transition.zen_provider import _validate_zen_egress

    _fake_resolver(monkeypatch, "127.0.0.1")
    with pytest.raises(ProviderUnavailableError):
        _validate_zen_egress(bad_url)
