"""User-bound client for the current MR-Mem core's HTTP contract.

Search results are derived context. Their result locators are not raw evidence.
No optional MR-Mem implementation package is imported by MR.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

_VALID_POLICY_PROFILES = frozenset({"production_assistant", "aml_benchmark"})
_VALID_SEARCH_MODES = frozenset({"path_a", "baseline"})
_VALID_READ_PROFILES = frozenset({"elastic", "aml", "compact"})


class MrMemUnavailable(RuntimeError):
    """An explicitly configured core failed; never reinterpret this as empty memory."""


def _is_internal_bypass_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "host.docker.internal") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Dotless Docker/Kubernetes service names (e.g. "mr-mem-aml")
        return "." not in host
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def _opener_for_url(base_url: str) -> OpenerDirector:
    host = urlsplit(base_url).hostname or ""
    if _is_internal_bypass_host(host):
        return build_opener(ProxyHandler({}), _NoRedirect())
    return build_opener(_NoRedirect())


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any,
                         headers: Any, newurl: Any) -> None:
        return None


@dataclass(frozen=True)
class MrMemClient:
    base_url: str
    user_id: str
    token_env: str | None = None
    timeout: float = 120.0
    exclusive_instance: bool = False
    policy_profile: str = "production_assistant"
    search_mode: str = "path_a"
    read_profile: str | None = "elastic"
    admin_token_env: str | None = None

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise ValueError("MR-Mem URL must be an HTTP(S) service origin")
        if not self.user_id.strip() or self.user_id != self.user_id.strip():
            raise ValueError("MR-Mem needs a nonempty, normalized user_id")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("MR-Mem timeout must be positive and finite")
        if self.token_env and not os.environ.get(self.token_env, "").strip():
            raise ValueError("MR-Mem authentication environment variable is missing")
        if self.admin_token_env and not os.environ.get(self.admin_token_env, "").strip():
            raise ValueError("MR-Mem admin authentication environment variable is missing")
        if self.policy_profile not in _VALID_POLICY_PROFILES:
            raise ValueError(
                "MR-Mem policy_profile must be 'production_assistant' or 'aml_benchmark'"
            )
        if self.search_mode not in _VALID_SEARCH_MODES:
            raise ValueError("MR-Mem search_mode must be 'path_a' or 'baseline'")
        if self.read_profile is not None and self.read_profile not in _VALID_READ_PROFILES:
            raise ValueError(
                "MR-Mem read_profile must be 'elastic', 'aml', 'compact', or None"
            )

    def _request(
        self,
        route: str,
        payload: dict[str, Any] | None,
        *,
        extra_headers: Mapping[str, str] | None = None,
        use_admin_token: bool = False,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        effective_token_env = (
            self.admin_token_env if (use_admin_token and self.admin_token_env) else self.token_env
        )
        if effective_token_env:
            token = os.environ.get(effective_token_env, "").strip()
            if not token:
                raise MrMemUnavailable("MR-Mem authentication environment variable is missing")
            headers["Authorization"] = "Bearer " + token
        body = None if payload is None else json.dumps(
            payload, ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
        request = Request(self.base_url.rstrip("/") + route, data=body, headers=headers)
        try:
            with _opener_for_url(self.base_url).open(request, timeout=self.timeout) as response:
                raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise MrMemUnavailable("MR-Mem response exceeds limit")
            result = json.loads(raw)
        except HTTPError as exc:
            # Do not expose server body, URLs, credentials or private message text.
            raise MrMemUnavailable(f"MR-Mem HTTP {exc.code}") from None
        except (URLError, OSError, ValueError) as exc:
            raise MrMemUnavailable("MR-Mem transport or JSON failure") from exc
        if not isinstance(result, dict):
            raise MrMemUnavailable("MR-Mem response must be an object")
        return result

    def add(self, *, request_id: str, session_id: str,
            messages: list[dict[str, Any]]) -> dict[str, Any]:
        if not request_id.strip() or not session_id.strip() or not messages:
            raise ValueError("stable request/session IDs and durable messages required")
        result = self._request("/add", {"request_id": request_id, "user_id": self.user_id,
                                      "session_id": session_id, "messages": messages})
        if (result.get("success") is not True or any(result.get(k) != v for k, v in
                {"request_id": request_id, "user_id": self.user_id,
                 "session_id": session_id}.items())):
            raise MrMemUnavailable("MR-Mem Add receipt does not match the request")
        return result

    def search(
        self,
        query: str,
        *,
        top_k: int = 20,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        if (not query.strip() or len(query) > 4096
                or type(top_k) is not int or not 1 <= top_k <= 100):
            raise ValueError("MR-Mem query needs 1..4096 characters and top_k in 1..100")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query,
            "top_k": top_k,
        }
        if self.search_mode == "path_a" and self.read_profile is not None:
            payload["profile"] = self.read_profile
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError("MR-Mem as_of must be a nonempty timestamp string")
            payload["as_of"] = as_of.strip()
        result = self._request(
            "/search",
            payload,
            extra_headers={
                "X-MRMem-Policy-Profile": self.policy_profile,
                "X-MRMem-Search-Mode": self.search_mode,
            },
        )
        data = result.get("data")
        if not isinstance(data, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("id"), str)
            or not row["id"].strip() or not isinstance(row.get("content"), str)
            for row in data
        ):
            raise MrMemUnavailable("MR-Mem Search returned malformed items")
        return result

    def discover(
        self,
        query: str,
        *,
        top_k: int = 2,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Orthogonal V_logic discovery endpoint (never mixed into routine /search)."""
        if (not query.strip() or len(query) > 4096
                or type(top_k) is not int or not 1 <= top_k <= 100):
            raise ValueError("MR-Mem discover query needs 1..4096 characters and top_k in 1..100")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query,
            "top_k": top_k,
        }
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError("MR-Mem as_of must be a nonempty timestamp string")
            payload["as_of"] = as_of.strip()
        result = self._request("/discover", payload)
        if not isinstance(result.get("data"), list):
            raise MrMemUnavailable("MR-Mem Discover returned malformed items")
        return result

    def purge(
        self,
        *,
        session_id: str | None = None,
        record_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Six-layer physical cascade erase bound to this client's user_id."""
        payload: dict[str, Any] = {"user_id": self.user_id}
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id.strip():
                raise ValueError("MR-Mem purge session_id must be a nonempty string")
            payload["session_id"] = session_id.strip()
        if record_ids is not None:
            if not isinstance(record_ids, list) or any(
                not isinstance(r, str) or not r.strip() for r in record_ids
            ):
                raise ValueError("MR-Mem purge record_ids must be a list of nonempty strings")
            payload["record_ids"] = [r.strip() for r in record_ids]
        return self._request("/admin/purge", payload, use_admin_token=True)

    def health(self) -> dict[str, Any]:
        return self._request("/health", None)

    def truespan_search(
        self,
        query: str,
        *,
        session_id: str | None = None,
        preset: str = "v4.1_interactive",
        as_of: str | None = None,
        include_proposal_context: bool = False,
        compile_profile: str | None = None,
    ) -> dict[str, Any]:
        """TrueSpan v4.1+ `/v1/memory/search` with optional pre-turn proposal context."""
        if not query.strip() or len(query) > 4096:
            raise ValueError("MR-Mem TrueSpan query needs 1..4096 characters")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query.strip(),
            "preset": preset,
        }
        if session_id is not None and session_id.strip():
            payload["session_id"] = session_id.strip()
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError("MR-Mem as_of must be a nonempty timestamp string")
            payload["as_of"] = as_of.strip()
        if include_proposal_context:
            payload["include_proposal_context"] = True
        if compile_profile is not None and compile_profile.strip():
            payload["compile_profile"] = compile_profile.strip()
        result = self._request("/v1/memory/search", payload)
        if not isinstance(result.get("summaries"), list) or not isinstance(
            result.get("spans"), list
        ):
            raise MrMemUnavailable("MR-Mem TrueSpan search returned malformed payload")
        return result

    def truespan_add(
        self,
        *,
        request_id: str,
        session_id: str,
        messages: list[dict[str, Any]],
        inline_proposal: Mapping[str, Any] | None = None,
        compile_profile: str | None = None,
        source_kind: str | None = None,
        window_sha256: str | None = None,
    ) -> dict[str, Any]:
        """TrueSpan v4.1+ `/v1/memory/add` carrying raw messages and optional `inline_proposal`."""
        if not request_id.strip() or not session_id.strip() or not messages:
            raise ValueError("stable request/session IDs and durable messages required")
        payload: dict[str, Any] = {
            "request_id": request_id.strip(),
            "user_id": self.user_id,
            "session_id": session_id.strip(),
            "messages": messages,
        }
        if inline_proposal is not None:
            payload["inline_proposal"] = dict(inline_proposal)
        if compile_profile is not None and compile_profile.strip():
            payload["compile_profile"] = compile_profile.strip()
        if source_kind is not None and source_kind.strip():
            payload["source_kind"] = source_kind.strip()
        if window_sha256 is not None and window_sha256.strip():
            payload["window_sha256"] = window_sha256.strip()
        extra_headers: dict[str, str] | None = (
            {"X-MRMem-Compile-Profile": compile_profile.strip()}
            if compile_profile and compile_profile.strip()
            else None
        )
        result = self._request("/v1/memory/add", payload, extra_headers=extra_headers)
        if result.get("status") not in ("committed", "duplicate_replayed"):
            raise MrMemUnavailable("MR-Mem TrueSpan Add returned unexpected status")
        return result

    def truespan_sleep(
        self,
        *,
        as_of: str | None = None,
        auto_wire_high_conf_after: bool = False,
    ) -> dict[str, Any]:
        """TrueSpan v4.1+ `/v1/memory/sleep` zero-LLM consolidation and SQL invariant audit."""
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "auto_wire_high_conf_after": bool(auto_wire_high_conf_after),
        }
        if as_of is not None and as_of.strip():
            payload["as_of"] = as_of.strip()
        return self._request("/v1/memory/sleep", payload)

    def flush(self) -> dict[str, Any]:
        # The current core HTTP flush is instance-wide, even if user_id is supplied.
        if not self.exclusive_instance:
            raise ValueError("MR-Mem HTTP Flush requires an explicitly exclusive instance")
        return self._request("/admin/flush", {}, use_admin_token=True)
