"""Zen hy3-free provider for MR SemanticCandidateProvider.

Uses the opencode.ai/zen free anonymous endpoint (hy3-free) to classify an
observation into a typed SemanticEventCandidate. Uses curl_cffi to bypass
Cloudflare 1010. Falls back to abstention (no candidates) on any failure —
this is a *proposal* layer; MR's canonical gate decides trust.

Contract:
  * keyless by default (anonymous endpoint). If OPENCODE_API_KEY is set,
    the request includes a Bearer header.
  * bounded request schema: model + messages + max_tokens + temperature=0.
  * timeout behavior: configurable ``timeout_s`` (default 60s).
  * provider failure -> abstention (returns ()).
  * no state write, no numeric affect authority.  Pure proposal layer.
  * no canonical write authority.
"""

from __future__ import annotations

import json
import os
from typing import Any, cast

from mind_runtime.contracts.telemetry import TelemetrySinkProtocol

# Both vendor adapters implement the same open, bounded proposal contract.
from mind_runtime.emotional_transition.glm_provider import (
    SYSTEM_PROMPT,
    _OpenAICompatSemanticProvider,
    _parse_json_reply,
)
from mind_runtime.emotional_transition.provider import validate_egress_url

_DEFAULT_ZEN_URL = "https://opencode.ai/zen/v1/chat/completions"
ZEN_URL = _DEFAULT_ZEN_URL
ZEN_MODEL = os.environ.get("ZEN_MODEL", "hy3-free")
_DEFAULT_ZEN_ALLOWED_HOSTS: tuple[str, ...] = ("opencode.ai",)

__all__ = ["SYSTEM_PROMPT", "ZEN_MODEL", "ZEN_URL", "ZenHy3Provider"]


def _validate_zen_egress(url: str, *, allowed_hosts: tuple[str, ...] = ()) -> None:
    """Validate Zen egress URL via shared SSRF guard while avoiding offline DNS for default host."""
    effective_hosts = allowed_hosts
    if not effective_hosts and url == _DEFAULT_ZEN_URL:
        effective_hosts = _DEFAULT_ZEN_ALLOWED_HOSTS
    validate_egress_url(url, allowed_hosts=effective_hosts)


class ZenHy3Provider(_OpenAICompatSemanticProvider):
    """Classify raw observations via the free zen hy3-free endpoint."""

    _provider_name = "zen"
    _requires_api_key = False

    def __init__(
        self,
        *,
        model: str = ZEN_MODEL,
        endpoint_url: str | None = None,
        allowed_hosts: tuple[str, ...] = (),
        timeout_s: float = 60.0,
        max_tokens: int = 320,
        telemetry_sink: TelemetrySinkProtocol | None = None,
    ) -> None:
        super().__init__(
            model=model,
            timeout_s=timeout_s,
            max_tokens=max_tokens,
            telemetry_sink=telemetry_sink,
        )
        self._endpoint_url = endpoint_url
        self._allowed_hosts = allowed_hosts

    def _classify(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        body = {
            "model": self._model,
            "messages": messages,
            "max_tokens": self._max_tokens,
            "temperature": 0.0,
        }
        url = self._endpoint_url if self._endpoint_url is not None else ZEN_URL
        # Gate: validate URL host before any network I/O to prevent SSRF.
        _validate_zen_egress(url, allowed_hosts=self._allowed_hosts)
        # Lazy import so the module can be imported on systems without
        # curl_cffi installed (the factory must still be importable).
        from curl_cffi import requests as curl_requests

        headers = {"Content-Type": "application/json"}
        key = os.environ.get("OPENCODE_API_KEY", "")
        if key:
            headers["Authorization"] = "Bearer " + key
        # allow_redirects=False: curl_cffi would otherwise follow any
        # 30x redirect to a private address, defeating validate_egress_url above.
        r = curl_requests.post(
            url,
            json=body,
            headers=headers,
            impersonate="chrome120",
            timeout=self._timeout_s,
            allow_redirects=False,
        )
        if r.status_code != 200:
            raise RuntimeError(f"Zen {r.status_code}: {r.text[:300]}")
        j = json.loads(r.text)
        msg = j.get("choices", [{}])[0].get("message", {})
        parsed, _ = _parse_json_reply(msg.get("content", "") or "", provider_label="Zen")
        return cast(dict[str, Any], parsed)
